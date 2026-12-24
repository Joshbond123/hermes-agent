import { memo, useEffect, useState, type ComponentType, type SVGProps } from 'react'
import type { Phase } from '../state'
import type { Message, Part, SharedFile, ToolPart } from '../types'
import { Markdown } from '../Markdown'
import { copyText, formatDuration, formatElapsed } from '../util'
import { FileCards } from './FileCard'
import { CheckIcon, ChevronIcon, CopyIcon, DownloadIcon, EyeIcon, FileIcon, FolderIcon, GlobeIcon, ListIcon, MonitorIcon, PencilIcon, RefreshIcon, SearchIcon, TerminalIcon, ToolIcon } from './Icons'

/**
 * Message rendering. What the assistant said is plain text on the page; what it did is a quiet list
 * of steps that is open while they run and folds to one line after; a file it hands over is a card.
 */

const TOOLS: Record<string, [string, ComponentType<SVGProps<SVGSVGElement>>]> = {
  web_search: ['Web search', GlobeIcon], fetch_url: ['Open page', GlobeIcon], browse: ['Browser', GlobeIcon],
  run_command: ['Terminal', TerminalIcon], cyber_run: ['Run tool', TerminalIcon], lab_exec: ['Lab terminal', TerminalIcon],
  read_file: ['Read file', FileIcon], write_file: ['Write file', PencilIcon], list_files: ['List files', FolderIcon], share_file: ['Share file', DownloadIcon],
  computer_info: ['System info', MonitorIcon], remember: ['Memory', PencilIcon], todo_list: ['Plan', ListIcon], job_status: ['Background job', EyeIcon],
  skill_search: ['Search skills', SearchIcon], skill_load: ['Load skill', FileIcon], skill_read: ['Read skill', FileIcon],
  tool_search: ['Search tools', SearchIcon], session_search: ['Search chats', SearchIcon],
}
const label = (name: string) => TOOLS[name]?.[0] ?? name.replace(/_/g, ' ')

/** How many steps a running list shows before the older ones are folded away. */
const RECENT = 8

/** Re-render every second while `active` so live elapsed timers tick. */
function useTick(active: boolean) {
  const [, setN] = useState(0)
  useEffect(() => {
    if (!active) return
    const id = setInterval(() => setN((n) => n + 1), 1000)
    return () => clearInterval(id)
  }, [active])
}

const elapsed = (t: ToolPart) => (t.startedAt ? formatElapsed((Date.now() - t.startedAt) / 1000) : '')

/** One step: what ran, on what, how it ended. The whole line opens its output. */
function Tool({ t }: { t: ToolPart }) {
  const [more, setMore] = useState(false)
  const running = t.status === 'running'
  useTick(running)
  const Icon = TOOLS[t.name]?.[1] ?? ToolIcon
  const hasDetail = Boolean(t.output || t.sources?.length || t.error || t.answer || (t.args && t.args.length > 60))
  const line = (
    <>
      <Icon className="tool-icon" />
      <span className="tool-name">{label(t.name)}</span>
      {t.args && <code className="tool-args">{t.args}</code>}
      <span className="tool-result">{running ? elapsed(t) : t.error ? 'Failed' : t.summary}</span>
      {t.duration_ms != null && !running && <span className="tool-time">{formatDuration(t.duration_ms)}</span>}
      {hasDetail && <ChevronIcon className="chev" />}
    </>
  )
  return (
    <li className={`tool tool-${t.status}`} data-testid="tool-row" data-tool={t.name} data-status={t.status}>
      {hasDetail
        ? <button type="button" className="tool-line" aria-expanded={more} onClick={() => setMore((v) => !v)}>{line}</button>
        : <div className="tool-line">{line}</div>}
      {more && (
        <div className="tool-detail">
          {t.args && t.args.length > 60 && <pre className="tool-out">{t.args}</pre>}
          {t.error && <p className="tool-error-text">{t.error}</p>}
          {t.answer && <p className="tool-answer" data-testid="tool-answer">{t.answer}</p>}
          {t.sources && t.sources.length > 0 && (
            <ul className="sources">{t.sources.map((s) => (
              <li key={s.url}>
                <a href={s.url} target="_blank" rel="noopener noreferrer">{s.title}</a> <span className="muted">{s.domain}</span>
                {s.snippet && <div className="muted tiny">{s.snippet}</div>}
              </li>
            ))}</ul>
          )}
          {t.output && <pre className="tool-out" tabIndex={0}>{t.output}</pre>}
        </div>
      )}
    </li>
  )
}

/** The steps between two pieces of text. `current` is true for the group the agent is still adding to. */
function Steps({ tools, current }: { tools: ToolPart[]; current: boolean }) {
  const running = tools.filter((t) => t.status === 'running')
  const busy = running.length > 0
  const [choice, setChoice] = useState<boolean | null>(null)
  const [all, setAll] = useState(false)
  useTick(busy)
  const open = choice ?? (busy || current)
  const failed = tools.filter((t) => t.status === 'error').length
  const total = tools.reduce((n, t) => n + (t.duration_ms ?? 0), 0)
  const hidden = current && !all && tools.length > RECENT + 1 ? tools.length - RECENT : 0
  return (
    <div className={`activity${open ? ' open' : ''}${busy ? ' running' : ''}`} data-testid="activity-group" data-open={open}>
      <button type="button" className="activity-head" aria-expanded={open} onClick={() => setChoice(!open)} data-testid="activity-toggle">
        <span className={`activity-title${busy ? ' shimmer' : ''}`}>{busy ? 'Working' : total >= 1000 ? `Worked for ${formatDuration(total)}` : 'Worked'}</span>
        <span className="activity-steps">{busy && !open ? label(running[0].name) : `${tools.length} ${tools.length === 1 ? 'step' : 'steps'}`}</span>
        {failed > 0 && <span className="activity-bad">{failed} failed</span>}
        <ChevronIcon className="chev" />
      </button>
      {open && (
        <ul className="tools">
          {hidden > 0 && <li className="tool"><button type="button" className="tool-line tool-earlier" onClick={() => setAll(true)}>Show {hidden} earlier steps</button></li>}
          {tools.slice(hidden).map((t) => <Tool key={t.id} t={t} />)}
        </ul>
      )}
    </div>
  )
}

/** Says that the agent is at work while neither text nor a running step shows it. */
function StatusLine({ phase, since }: { phase: Phase | null; since: number }) {
  useTick(true)
  const seconds = Math.max(0, (Date.now() - since) / 1000)
  const text = phase === 'connecting' ? 'Connecting' : phase === 'thinking' ? 'Thinking' : 'Working'
  return (
    <div className="status-line" data-testid="status-line" role="status" data-phase={phase ?? ''}>
      <span className="shimmer" data-testid="thinking">{text}</span>
      {seconds >= 3 && <span className="status-time">{formatElapsed(seconds)}</span>}
    </div>
  )
}

/**
 * What the app itself did along the way (a retry, a switched model). Only the newest one shows while the
 * agent works, and all of them wait behind one line afterwards. A real error always stays in view.
 */
function Notes({ notices, live }: { notices: NonNullable<Message['notices']>; live: boolean }) {
  const errors = notices.filter((n) => n.level === 'error')
  const notes = notices.filter((n) => n.level !== 'error')
  return (
    <>
      {errors.map((n, i) => <div key={i} className="notice error" role="alert" data-testid="notice">{n.text}</div>)}
      {live && notes.length > 0 && <p className="note" data-testid="notice">{notes[notes.length - 1].text}</p>}
      {!live && notes.length > 0 && (
        <details className="notes" data-testid="notes">
          <summary>{notes.length === 1 ? '1 note about this run' : `${notes.length} notes about this run`}</summary>
          {notes.map((n, i) => <p key={i} className="note">{n.text}</p>)}
        </details>
      )}
    </>
  )
}

function renderParts(parts: Part[], live: boolean) {
  const out: React.ReactNode[] = []
  const last = parts.reduce((n, p, i) => (p.type === 'tool' || p.text.trim() ? i : n), -1)
  let tools: ToolPart[] = []
  const flush = (key: string, current: boolean) => {
    if (tools.length) { out.push(<Steps key={`a-${key}`} tools={tools} current={current} />); tools = [] }
  }
  let group = 0
  parts.forEach((p, i) => {
    if (p.type === 'tool') { tools.push(p); return }
    if (!p.text.trim()) return
    flush(String(group++), false)
    // An update is the model's own note on the step it was about to run, never the answer.
    if (p.role === 'update') out.push(<div key={`u-${i}`} className="step-update" data-testid="step-update"><Markdown text={p.text} /></div>)
    else out.push(<Markdown key={`t-${i}`} text={p.text} streaming={live && i === last} />)
  })
  flush(String(group), live)
  return out
}

/** Every file handed over in this message, once, in its latest state. */
function sharedFiles(tools: ToolPart[]): SharedFile[] {
  const byPath = new Map<string, SharedFile>()
  for (const t of tools) for (const f of t.files ?? []) byPath.set(f.path, f)
  return [...byPath.values()]
}

/** The words of a message without any formatting: what is left when its normal view fails. */
export function PlainMessage({ m, onRetry }: { m: Message; onRetry: () => void }) {
  const text = m.content || m.parts.map((p) => (p.type === 'text' ? p.text : '')).filter(Boolean).join('\n\n')
  return (
    <article className={`msg ${m.role}`} data-testid="message" data-role={m.role} data-plain="true">
      <div className="msg-body plain-text">{text}</div>
      <div className="notice warn">This message is shown as plain text because its formatting failed. <button type="button" className="link" onClick={onRetry}>Try again</button></div>
    </article>
  )
}

interface Props {
  m: Message
  live: boolean
  phase: Phase | null
  isLast: boolean
  busy: boolean
  onRegenerate: () => void
}

export const MessageView = memo(function MessageView({ m, live, phase, isLast, busy, onRegenerate }: Props) {
  const [copied, setCopied] = useState(false)
  const texts = m.parts.filter((p): p is { type: 'text'; text: string; role?: 'answer' | 'update' } => p.type === 'text').filter((p) => p.text.trim())
  const answers = texts.filter((p) => p.role !== 'update')
  const text = m.content || (answers.length ? answers : texts).map((p) => p.text).join('\n\n')
  const copy = async () => { if (await copyText(text)) { setCopied(true); setTimeout(() => setCopied(false), 1500) } }

  const copyButton = (
    <button type="button" className="icon-btn" onClick={copy} aria-label={copied ? 'Copied' : 'Copy'} title={copied ? 'Copied' : 'Copy'} data-testid="copy-message">{copied ? <CheckIcon /> : <CopyIcon />}</button>
  )

  if (m.role === 'user') {
    return (
      <article className="msg user" data-testid="message" data-role="user">
        <div className="msg-body user-text">{text}</div>
        {m.attachments?.length ? <ul className="chips">{m.attachments.map((a) => <li key={a.name} className="chip" title={a.workspace_path ?? a.name}><FileIcon width={14} height={14} />{a.name}</li>)}</ul> : null}
        <div className="msg-actions">{copyButton}</div>
      </article>
    )
  }

  const hasText = m.parts.some((p) => p.type === 'text' && p.text.trim())
  const err = m.error ?? m.meta?.error
  const retryable = m.status === 'error' || m.status === 'interrupted'
  const tools = m.parts.filter((p): p is ToolPart => p.type === 'tool')
  const files = sharedFiles(tools)
  const retry = retryable ? 'Retry' : 'Regenerate'
  // Running steps and arriving text already show what is happening.
  const quiet = phase !== 'streaming' && !tools.some((t) => t.status === 'running')
  return (
    <article className="msg assistant" data-testid="message" data-role="assistant" data-status={m.status} data-live={live}>
      <div className="msg-body">
        {renderParts(m.parts, live)}
        {live && quiet && <div className="live-status" data-testid="live-status"><StatusLine phase={phase} since={(m.created_at ?? Date.now() / 1000) * 1000} /></div>}
      </div>
      {files.length > 0 && <FileCards files={files} />}
      <Notes notices={m.notices ?? []} live={live} />
      {m.status === 'cancelled' && <div className="status-note" data-testid="stopped-note">{hasText ? 'Stopped.' : 'Stopped before anything was written.'}</div>}
      {m.status === 'length' && <div className="notice warn">The answer reached the model's length limit and was cut off.</div>}
      {m.status === 'interrupted' && <div className="notice warn" data-testid="interrupted-note">This response was interrupted{err?.message && err.code === 'connection_lost' ? `: ${err.message}` : ''}. {hasText ? 'What was written so far is kept above.' : ''}</div>}
      {m.status === 'error' && <div className="notice error" role="alert" data-testid="error-note">{err?.message ?? 'The response failed.'}</div>}
      {!live && (
        <div className="msg-actions">
          {text && copyButton}
          {isLast && !busy && (
            <button type="button" className={retryable ? 'btn small' : 'icon-btn'} onClick={onRegenerate} aria-label={retry} title={retry} data-testid="regenerate"><RefreshIcon />{retryable && retry}</button>
          )}
          {m.meta?.duration_ms != null && m.status === 'stop' && (
            <span className="muted tiny meta">
              {m.meta.model ? `${m.meta.model.split('/').pop()} · ` : ''}
              {formatDuration(m.meta.duration_ms)}{m.meta.tool_calls ? ` · ${m.meta.tool_calls} tool call${m.meta.tool_calls > 1 ? 's' : ''}` : ''}
            </span>
          )}
        </div>
      )}
    </article>
  )
})
