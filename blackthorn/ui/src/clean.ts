/**
 * What the server sent, in the shape the screen expects.
 *
 * React takes the whole page down when a component meets a value it cannot draw (an object where text
 * belongs, a missing list). One odd field in one old chat must never cost the user the chat, so every
 * answer passes through here first: a wrong field gets a harmless value and a broken row is left out.
 */
import type { ColabAccount, ColabSummary } from './colab'
import type { ModelCatalogue, ModelOption } from './models'
import type { AttachmentInfo, ComputerStatus, ComputerUsage, Message, MessageMeta, Part, PrivacyStatus, RunError, ServerEvent, Session, SharedFile, Source, Status, ToolPart, VersionInfo } from './types'

type Row = Record<string, unknown>

const isRow = (v: unknown): v is Row => typeof v === 'object' && v !== null && !Array.isArray(v)
const row = (v: unknown): Row => (isRow(v) ? v : {})
const rows = (v: unknown): Row[] => (Array.isArray(v) ? v.filter(isRow) : [])

/** Text to draw. An object says what it can about itself instead of breaking the page. */
export function str(v: unknown, fallback = ''): string {
  if (typeof v === 'string') return v
  if (typeof v === 'number' || typeof v === 'boolean') return String(v)
  if (isRow(v)) {
    const said = v.message ?? v.error ?? v.detail
    if (typeof said === 'string') return said
    try { return JSON.stringify(v).slice(0, 300) } catch { return fallback }
  }
  return fallback
}
const num = (v: unknown, fallback = 0): number => {
  const n = typeof v === 'string' && v.trim() ? Number(v) : v
  return typeof n === 'number' && Number.isFinite(n) ? n : fallback
}
const optNum = (v: unknown): number | undefined => (v == null || Number.isNaN(num(v, NaN)) ? undefined : num(v))
const optStr = (v: unknown): string | undefined => (v == null ? undefined : str(v) || undefined)

/** Every field that is present and is not plain text or a number becomes text; the rest is kept as it is. */
function flat(v: Row, keep: readonly string[] = []): Row {
  const out: Row = {}
  for (const [k, x] of Object.entries(v)) out[k] = isRow(x) && !keep.includes(k) ? str(x) : x
  return out
}

export function session(v: unknown): Session {
  const s = row(v)
  return {
    id: str(s.id), title: str(s.title).trim() || 'New chat', pinned: Boolean(s.pinned), archived: Boolean(s.archived),
    created_at: optNum(s.created_at), updated_at: optNum(s.updated_at), message_count: num(s.message_count), model: str(s.model),
  }
}
/** The list, or null when the answer holds no list at all (that is a failed request, not an empty history). */
export const sessions = (v: unknown): Session[] | null => (Array.isArray(row(v).sessions) ? rows(row(v).sessions).map(session).filter((s) => s.id) : null)

const source = (v: Row): Source => ({ title: str(v.title) || str(v.url), url: str(v.url), domain: str(v.domain), snippet: optStr(v.snippet) })
export function sharedFile(v: unknown): SharedFile {
  const f = row(v)
  const path = str(f.path)
  return { path, name: str(f.name) || path.split('/').pop() || 'file', size: num(f.size), dir: Boolean(f.dir), mtime: num(f.mtime) }
}
const files = (v: unknown): SharedFile[] | undefined => (Array.isArray(v) ? rows(v).map(sharedFile).filter((f) => f.path) : undefined)
const sources = (v: unknown): Source[] | undefined => (Array.isArray(v) ? rows(v).map(source) : undefined)

const TOOL_STATUS = ['running', 'ok', 'error', 'cancelled']
function part(p: Row, i: number): Part | null {
  if (p.type === 'tool') {
    const status = str(p.status)
    return {
      ...flat(p), type: 'tool', id: str(p.id) || `t${i}`, name: str(p.name) || 'tool', args: str(p.args), summary: str(p.summary),
      status: (TOOL_STATUS.includes(status) ? status : 'ok') as ToolPart['status'],
      duration_ms: optNum(p.duration_ms), output: optStr(p.output), answer: optStr(p.answer), error: optStr(p.error),
      sources: sources(p.sources), files: files(p.files),
    }
  }
  if (p.type !== 'text' || p.text == null) return null
  return { type: 'text', text: str(p.text), ...(p.role === 'update' || p.role === 'answer' ? { role: p.role } : {}) }
}

const STATUSES = ['streaming', 'stop', 'length', 'cancelled', 'error', 'interrupted', '']
const runError = (v: unknown): RunError | undefined => (v == null ? undefined : { code: str(row(v).code), message: str(v, 'The response failed.'), retryable: Boolean(row(v).retryable) })
function meta(v: unknown): MessageMeta | undefined {
  if (!isRow(v)) return undefined
  const usage = row(v.usage)
  return {
    model: optStr(v.model), duration_ms: optNum(v.duration_ms), first_token_ms: optNum(v.first_token_ms), steps: optNum(v.steps), tool_calls: optNum(v.tool_calls),
    error: runError(v.error), usage: { prompt: num(usage.prompt), completion: num(usage.completion) },
  }
}
function message(m: Row, i: number): Message {
  const content = str(m.content)
  const parts = rows(m.parts).map(part).filter((p): p is Part => p !== null)
  const status = str(m.status)
  const attachments: AttachmentInfo[] = rows(m.attachments).map((a) => ({ name: str(a.name) || 'file', chars: num(a.chars), workspace_path: optStr(a.workspace_path) }))
  return {
    id: str(m.id) || `m${i}`, seq: optNum(m.seq), role: m.role === 'user' ? 'user' : 'assistant', content,
    parts: parts.length || !content ? parts : [{ type: 'text', text: content }],
    status: (STATUSES.includes(status) ? status : 'stop') as Status, created_at: optNum(m.created_at), meta: meta(m.meta), ...(attachments.length ? { attachments } : {}),
  }
}
export function conversation(v: unknown, id: string): { session: Session; messages: Message[]; live_run: { run_id: string; last_seq: number } | null } | null {
  const c = row(v)
  if (!isRow(c.session) || !Array.isArray(c.messages)) return null
  const live = row(c.live_run)
  return {
    session: { ...session(c.session), id: str(row(c.session).id) || id },
    messages: rows(c.messages).map(message),
    live_run: live.run_id ? { run_id: str(live.run_id), last_seq: num(live.last_seq) } : null,
  }
}

export function privacy(v: unknown): PrivacyStatus {
  const p = row(v)
  return {
    ...flat(p, ['verification', 'profile']),
    // Older servers name it only inside the profile.
    configured: typeof p.configured === 'boolean' ? p.configured : row(p.profile).configured === true,
    verification: isRow(p.verification) ? { ...p.verification, age_s: optNum(p.verification.age_s) } : undefined,
    components: rows(p.components).map((c) => ({ name: str(c.name), status: str(c.status), detail: str(c.detail) })),
  } as PrivacyStatus
}
export function computerStatus(v: unknown): ComputerStatus {
  const s = row(v)
  const box = row(s.sandbox)
  return {
    ...flat(s, ['privacy', 'checkpoint']), state: str(s.state, 'OFF') || 'OFF', name: str(s.name), error: str(s.error), agent_using: Boolean(s.agent_using),
    sandbox: isRow(s.sandbox) ? str(box.id ?? box.sandbox_id) : str(s.sandbox), boot: str(s.boot), workspace: str(s.workspace), provider: str(s.provider),
    idle_seconds: num(s.idle_seconds), idle_stop_seconds: num(s.idle_stop_seconds, 10800),
    privacy_reason: str(s.privacy_reason), privacy: isRow(s.privacy) ? privacy(s.privacy) : undefined,
  } as ComputerStatus
}
export function computerUsage(v: unknown): ComputerUsage {
  const u = row(v)
  return { ...flat(u), state: str(u.state, 'OFF') || 'OFF', hours_used: num(u.hours_used), sandbox: str(u.sandbox), month: str(u.month) } as ComputerUsage
}

const model = (m: Row): ModelOption => ({
  ...flat(m), id: str(m.id), label: str(m.label) || str(m.id), provider: str(m.provider), model: str(m.model),
  available: Boolean(m.available), reason: str(m.reason), detail: str(m.detail), active: Boolean(m.active),
})
export function catalogue(v: unknown): ModelCatalogue {
  const c = row(v)
  return { ...c, models: rows(c.models).map(model).filter((m) => m.id), active: str(c.active), default: str(c.default) }
}

export function version(v: unknown): VersionInfo {
  const x = row(v)
  return { ...x, version: str(x.version), commit: str(x.commit), ui: { hash: optStr(row(x.ui).hash) } } as VersionInfo
}

export function colab(v: unknown): ColabSummary {
  const c = row(v)
  return {
    accounts: rows(c.accounts).map((a) => ({ ...flat(a, ['runtime']), id: str(a.id), label: str(a.label), email: str(a.email), status: str(a.status), runtime: isRow(a.runtime) ? flat(a.runtime) : undefined }) as ColabAccount),
    connected: num(c.connected), authorizing: num(c.authorizing), active: optStr(c.active) ?? null, cli_installed: Boolean(c.cli_installed),
  }
}

/** The numbers and words of the GPU answer that are drawn in the header; its nested parts keep their own shape. */
export function kaggle<T>(v: unknown): T {
  const k = row(v)
  const usage = row(k.usage)
  const nested = (x: unknown) => (isRow(x) ? flat(x, ['health', 'power', 'recovery', 'tpu']) : undefined)
  return {
    ...k, label: str(k.label), kernel: str(k.kernel), model: str(k.model), url: str(k.url),
    health: isRow(k.health) ? { ...nested(k.health), ok: k.health.ok === true, status: str(k.health.status), latency_ms: optNum(k.health.latency_ms) } : undefined,
    power: nested(k.power), primary: nested(k.primary), backup: nested(k.backup),
    usage: isRow(k.usage) ? { ...flat(usage, ['tpu']), hours_total: num(usage.hours_total), hours_used: num(usage.hours_used), hours_remaining: num(usage.hours_remaining), percent_used: num(usage.percent_used), current_session_seconds: num(usage.current_session_seconds) } : undefined,
    rotation: isRow(k.rotation) ? { ...k.rotation, history: rows(k.rotation.history) } : undefined,
    settings: isRow(k.settings) ? { ...k.settings, idle_choices: Array.isArray(k.settings.idle_choices) ? k.settings.idle_choices.filter((n) => typeof n === 'number') : [] } : undefined,
  } as T
}

/** A stream event, or null when it cannot be used. Its text and lists are safe to draw. */
export function event(v: unknown): ServerEvent | null {
  if (!isRow(v) || typeof v.type !== 'string') return null
  const e: Row = { ...v }
  switch (v.type) {
    case 'text.delta': e.text = str(v.text); break
    case 'run.start': e.session = { ...session(v.session), id: str(row(v.session).id) || str(v.session_id) }; e.model = str(v.model); break
    case 'tool.start': e.name = str(v.name) || 'tool'; e.summary = str(v.summary); break
    case 'tool.end': Object.assign(e, { summary: str(v.summary), error: optStr(v.error), output: optStr(v.output), answer: optStr(v.answer), sources: sources(v.sources), files: files(v.files) }); break
    case 'notice': e.text = str(v.text); break
    case 'error': e.message = str(v.message, 'The response failed.') || 'The response failed.'; e.code = str(v.code); break
    case 'run.end': e.status = STATUSES.includes(str(v.status)) ? str(v.status) : 'stop'; e.model = optStr(v.model); break
  }
  return e as unknown as ServerEvent
}
