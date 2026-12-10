import { describe, expect, it } from 'vitest'
import { initialState, reducer, sortSessions, type AppState } from './state'
import type { ServerEvent, Session } from './types'

const sess = (id: string, extra: Partial<Session> = {}): Session => ({ id, title: id, pinned: false, archived: false, updated_at: 1, message_count: 2, ...extra })
const E = (e: Record<string, unknown>, seq = 1) => ({ seq, ...e }) as unknown as ServerEvent
const run = (s: AppState, e: ServerEvent) => reducer(s, { type: 'run/event', event: e })

function started(): AppState {
  let s = reducer(initialState(), { type: 'send/start', userId: 'tmp-u', assistantId: 'tmpa-a', text: 'hello' })
  s = run(s, E({ type: 'run.start', run_id: 'run_1', session_id: 'S1', assistant_id: 'A1', user_id: 'U1', model: 'm', created: true, session: sess('S1', { title: 'hello' }) }))
  return s
}

describe('streaming reducer', () => {
  it('swaps temporary ids for server ids and registers the session', () => {
    const s = started()
    expect(s.chat.sessionId).toBe('S1')
    expect(s.chat.messages.map((m) => m.id)).toEqual(['U1', 'A1'])
    expect(s.chat.run).toMatchObject({ runId: 'run_1', assistantId: 'A1', phase: 'waiting' })
    expect(s.sessions[0]).toMatchObject({ id: 'S1', title: 'hello' })
  })

  it('a long-running tool keeps reporting progress instead of looking frozen', () => {
    let s = started()
    s = run(s, E({ type: 'tool.start', id: 't1', name: 'run_command', summary: '$ install', step: 1 }, 2))
    s = run(s, E({ type: 'tool.progress', id: 't1', name: 'run_command', elapsed_s: 30, step: 1 }, 3))
    s = run(s, E({ type: 'tool.progress', id: 't1', name: 'run_command', elapsed_s: 60, step: 1 }, 4))
    const part = s.chat.messages.filter((m) => m.role === 'assistant')[0].parts[0]
    expect(part).toMatchObject({ id: 't1', status: 'running', elapsed_s: 60 })
    // a progress heartbeat means the run is alive: no spinner-from-silence state
    expect(s.chat.run).not.toBeNull()
  })

  it('builds ONE continuous assistant message with ordered text and tool parts', () => {
    let s = started()
    s = run(s, E({ type: 'text.delta', text: 'Let me ' }, 2))
    s = run(s, E({ type: 'text.delta', text: 'check.' }, 3))
    s = run(s, E({ type: 'tool.start', id: 't1', name: 'run_command', summary: '$ ls', step: 1 }, 4))
    s = run(s, E({ type: 'tool.end', id: 't1', name: 'run_command', status: 'ok', summary: 'exit code 0', duration_ms: 120, output: 'a.txt' }, 5))
    s = run(s, E({ type: 'text.delta', text: 'Done.' }, 6))
    s = run(s, E({ type: 'run.end', status: 'stop', duration_ms: 900, message_id: 'A1', session_id: 'S1', steps: 2, tool_calls: 1 }, 7))
    const assistant = s.chat.messages.filter((m) => m.role === 'assistant')
    expect(assistant).toHaveLength(1)
    expect(assistant[0].parts.map((p) => p.type)).toEqual(['text', 'tool', 'text'])
    expect(assistant[0].parts[0]).toEqual({ type: 'text', text: 'Let me check.' })
    expect(assistant[0].parts[1]).toMatchObject({ args: '$ ls', summary: 'exit code 0', status: 'ok', duration_ms: 120 })
    expect(assistant[0].content).toBe('Let me check.\n\nDone.')
    expect(assistant[0].status).toBe('stop')
    expect(s.chat.run).toBeNull()
  })

  it('keeps internal compaction out of the assistant reply while preserving exact response bytes', () => {
    let s = started()
    s = run(s, E({ type: 'internal.compaction', stage: 'history', count: 14 }, 2))
    s = run(s, E({ type: 'internal.compaction', stage: 'mid_task' }, 3))
    s = run(s, E({ type: 'text.delta', text: '  Earlier turns were compacted.\n' }, 4))
    s = run(s, E({ type: 'text.delta', text: 'Real reply.  ' }, 5))
    s = run(s, E({ type: 'run.end', status: 'stop', duration_ms: 100,
      message_id: 'A1', session_id: 'S1', steps: 1, tool_calls: 0 }, 6))
    expect(s.chat.messages[1].notices).toBeUndefined()
    expect(s.chat.messages[1].content).toBe('  Earlier turns were compacted.\nReal reply.  ')
    expect(s.chat.messages[1].parts).toEqual([{ type: 'text', text: '  Earlier turns were compacted.\nReal reply.  ' }])
  })

  it('never shows reasoning: thinking events only toggle an indicator', () => {
    let s = started()
    s = run(s, E({ type: 'thinking', state: 'start' }, 2))
    expect(s.chat.messages[1].thinkingSince).toBeTypeOf('number')
    expect(s.chat.run?.phase).toBe('thinking')
    s = run(s, E({ type: 'text.delta', text: 'Hi' }, 3))
    expect(s.chat.messages[1].thinkingSince).toBeNull()
    expect(s.chat.messages[1].parts).toEqual([{ type: 'text', text: 'Hi' }])
  })

  it('marks running tools as cancelled/error when the run ends, and keeps the error', () => {
    let s = started()
    s = run(s, E({ type: 'tool.start', id: 't1', name: 'run_command', summary: '$ sleep 99' }, 2))
    s = run(s, E({ type: 'run.end', status: 'cancelled', duration_ms: 5, message_id: 'A1', session_id: 'S1', steps: 1, tool_calls: 1 }, 3))
    expect(s.chat.messages[1].status).toBe('cancelled')
    expect(s.chat.messages[1].parts[0]).toMatchObject({ status: 'cancelled' })
    let e = started()
    e = run(e, E({ type: 'error', code: 'gpu_dropped', message: 'dropped', retryable: false }, 2))
    e = run(e, E({ type: 'run.end', status: 'error', duration_ms: 5, message_id: 'A1', session_id: 'S1', steps: 1, tool_calls: 0 }, 3))
    expect(e.chat.messages[1]).toMatchObject({ status: 'error', error: { code: 'gpu_dropped' } })
  })

  it('send/failed removes both optimistic messages (draft is restored by the composer)', () => {
    let s = reducer(initialState(), { type: 'send/start', userId: 'tmp-u', assistantId: 'tmpa-a', text: 'x' })
    s = reducer(s, { type: 'send/failed', userId: 'tmp-u', assistantId: 'tmpa-a' })
    expect(s.chat.messages).toEqual([])
    expect(s.chat.run).toBeNull()
  })

  it('regenerate replaces the last assistant message', () => {
    let s = started()
    s = run(s, E({ type: 'text.delta', text: 'first' }, 2))
    s = run(s, E({ type: 'run.end', status: 'stop', duration_ms: 1, message_id: 'A1', session_id: 'S1', steps: 1, tool_calls: 0 }, 3))
    s = reducer(s, { type: 'regenerate/start', assistantId: 'tmpa-b' })
    expect(s.chat.messages.map((m) => m.role)).toEqual(['user', 'assistant'])
    expect(s.chat.messages[1]).toMatchObject({ id: 'tmpa-b', parts: [], status: 'streaming' })
  })

  it('re-attaching replays the whole run into a fresh placeholder (refresh mid-stream)', () => {
    let s = reducer(initialState(), { type: 'chat/loaded', session: sess('S1'), messages: [
      { id: 'U1', role: 'user', parts: [{ type: 'text', text: 'q' }], content: 'q', status: '' },
      { id: 'A1', role: 'assistant', parts: [{ type: 'text', text: 'partial saved' }], content: 'partial saved', status: 'streaming' },
    ] })
    s = reducer(s, { type: 'attach/start', assistantId: 'tmpa-x', runId: 'run_1' })
    expect(s.chat.messages).toHaveLength(2)
    s = run(s, E({ type: 'run.start', run_id: 'run_1', session_id: 'S1', assistant_id: 'A1', user_id: 'U1', model: 'm', created: false, session: sess('S1') }, 1))
    s = run(s, E({ type: 'text.delta', text: 'full ' }, 2))
    s = run(s, E({ type: 'text.delta', text: 'answer' }, 3))
    s = run(s, E({ type: 'run.end', status: 'stop', duration_ms: 1, message_id: 'A1', session_id: 'S1', steps: 1, tool_calls: 0 }, 4))
    expect(s.chat.messages).toHaveLength(2)
    expect(s.chat.messages[1]).toMatchObject({ id: 'A1', content: 'full answer', status: 'stop' })
  })

  it('run/lost keeps the partial text and marks the message interrupted', () => {
    let s = started()
    s = run(s, E({ type: 'text.delta', text: 'partial' }, 2))
    s = reducer(s, { type: 'run/lost', message: 'connection lost' })
    expect(s.chat.messages[1]).toMatchObject({ status: 'interrupted', error: { code: 'connection_lost' } })
    expect(s.chat.messages[1].parts).toEqual([{ type: 'text', text: 'partial' }])
    expect(s.chat.run).toBeNull()
  })
})

describe('history list reducer', () => {
  it('pinned first, then most recent', () => {
    const list = sortSessions([sess('a', { updated_at: 5 }), sess('b', { updated_at: 9 }), sess('c', { updated_at: 1, pinned: true })])
    expect(list.map((s) => s.id)).toEqual(['c', 'b', 'a'])
  })
  it('archive moves a session between lists; pin reorders; delete clears the open chat', () => {
    let s = reducer(initialState(), { type: 'sessions/loaded', sessions: [sess('a', { updated_at: 2 }), sess('b', { updated_at: 1 })] })
    s = reducer(s, { type: 'archived/loaded', sessions: [] })
    s = reducer(s, { type: 'session/patched', session: sess('b', { pinned: true, updated_at: 1 }) })
    expect(s.sessions.map((x) => x.id)).toEqual(['b', 'a'])
    s = reducer(s, { type: 'session/patched', session: sess('a', { archived: true }) })
    expect(s.sessions.map((x) => x.id)).toEqual(['b'])
    expect(s.archived?.map((x) => x.id)).toEqual(['a'])
    s = reducer(s, { type: 'session/patched', session: sess('a', { archived: false }) })
    expect(s.archived).toEqual([])
    s = reducer(s, { type: 'chat/loaded', session: sess('a'), messages: [] })
    s = reducer(s, { type: 'session/removed', id: 'a' })
    expect(s.chat.sessionId).toBeNull()
    expect(s.sessions.map((x) => x.id)).toEqual(['b'])
  })
})

describe('execution updates are kept apart from the answer', () => {
  const tool = (id: string, seq: number) => [
    E({ type: 'tool.start', id, name: 'run_command', summary: '$ ls', step: 1 }, seq),
    E({ type: 'tool.end', id, name: 'run_command', status: 'ok', summary: '3 files', duration_ms: 5, step: 1 }, seq + 1),
  ]

  it('labels the narration of a step as an update and keeps the final answer separate', () => {
    let s = started()
    s = run(s, E({ type: 'text.delta', text: 'Let me list the files.' }, 2))
    s = run(s, E({ type: 'text.role', role: 'update' }, 3))
    for (const e of tool('t1', 4)) s = run(s, e)
    s = run(s, E({ type: 'text.delta', text: 'There are three files.' }, 6))
    let m = s.chat.messages.filter((x) => x.role === 'assistant')[0]
    expect(m.parts[0]).toMatchObject({ type: 'text', role: 'update', text: 'Let me list the files.' })
    expect(m.parts[2]).toMatchObject({ type: 'text', text: 'There are three files.' })
    expect(m.parts[2]).not.toHaveProperty('role')
    s = run(s, E({ type: 'run.end', status: 'stop', duration_ms: 900, message_id: 'A1', session_id: 'S1', steps: 2, tool_calls: 1 }, 7))
    m = s.chat.messages.filter((x) => x.role === 'assistant')[0]
    expect(m.content).toBe('There are three files.')
  })

  it('never joins later text onto an update, and never labels the answer', () => {
    let s = started()
    s = run(s, E({ type: 'text.delta', text: 'Now I will check the folder.' }, 2))
    s = run(s, E({ type: 'text.role', role: 'update' }, 3))
    s = run(s, E({ type: 'text.delta', text: 'The folder is empty.' }, 4))
    s = run(s, E({ type: 'text.role', role: 'answer' }, 5))
    s = run(s, E({ type: 'text.delta', text: ' Nothing else was found.' }, 6))
    const m = s.chat.messages.filter((x) => x.role === 'assistant')[0]
    expect(m.parts).toEqual([
      { type: 'text', text: 'Now I will check the folder.', role: 'update' },
      { type: 'text', text: 'The folder is empty. Nothing else was found.' },
    ])
  })

  it('context events stay internal and are never shown as a reply', () => {
    let s = started()
    s = run(s, E({ type: 'internal.context', window: 262144, budget: 260096 }, 2))
    s = run(s, E({ type: 'internal.compaction', stage: 'mid_task' }, 3))
    s = run(s, E({ type: 'text.delta', text: 'Done.' }, 4))
    const m = s.chat.messages.filter((x) => x.role === 'assistant')[0]
    expect(m.parts).toEqual([{ type: 'text', text: 'Done.' }])
    expect(m.notices).toBeUndefined()
  })
})
