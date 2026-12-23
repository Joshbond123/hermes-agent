import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError } from '../api'
import { parentOf, useFiles } from '../files'
import { CodeBlock, Markdown } from '../Markdown'
import type { FileEntry, FileListing, FilePreview } from '../types'
import { formatBytes, timeAgo } from '../util'
import { FileTile } from './FileCard'
import { BackIcon, CloseIcon, DownloadIcon, EyeIcon, FolderIcon, LockIcon, OpenIcon, RefreshIcon } from './Icons'

const failure = (err: unknown) => (err instanceof ApiError ? err : new ApiError(0, 'files_unavailable', 'The files could not be read.'))
const extension = (name: string) => /\.([a-z0-9]+)$/i.exec(name)?.[1]?.toLowerCase()

/** Loads again when `key` changes; what is on screen stays there until the new answer is in. */
function useLoaded<T>(key: string, load: () => Promise<T>) {
  const [state, setState] = useState<{ of: string; data: T | null; error: ApiError | null; busy: boolean }>({ of: '', data: null, error: null, busy: true })
  const turn = useRef(0)
  const run = useCallback(async (of: string, how: () => Promise<T>) => {
    const mine = ++turn.current
    setState((s) => (s.of === of ? { ...s, busy: true } : { of, data: null, error: null, busy: true }))
    try {
      const data = await how()
      if (mine === turn.current) setState({ of, data, error: null, busy: false })
    } catch (err) {
      if (mine === turn.current) setState({ of, data: null, error: failure(err), busy: false })
    }
  }, [])
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { void run(key, load); return () => { turn.current++ } }, [key])
  return { ...state, run: (how: () => Promise<T>) => run(key, how) }
}

function Paused({ busy, onStart }: { busy: boolean; onStart: () => void }) {
  return (
    <div className="files-empty" data-testid="files-paused">
      <FolderIcon width={28} height={28} />
      <p>{busy ? 'Starting the computer. This takes about a minute.' : 'The computer is paused. Your files are kept.'}</p>
      <button type="button" className="btn primary" onClick={onStart} disabled={busy} data-testid="files-start">{busy ? 'Starting…' : 'Start computer'}</button>
    </div>
  )
}

function Problem({ error, onRetry }: { error: ApiError; onRetry: () => void }) {
  return (
    <div className="files-empty" role="alert" data-testid="files-error">
      <p>{error.message}</p>
      <button type="button" className="btn" onClick={onRetry}>Try again</button>
    </div>
  )
}

function Row({ e }: { e: FileEntry }) {
  const files = useFiles()
  const busy = files.downloading === e.path
  const detail = e.dir ? (e.items === undefined ? 'Folder' : e.items === 1 ? '1 item' : `${e.items} items`) : formatBytes(e.size)
  return (
    <li className={`f-item${e.hidden ? ' is-hidden' : ''}`} data-testid="files-row" data-path={e.path} data-dir={e.dir}>
      <button type="button" className="f-open" disabled={e.locked} onClick={() => files.show({ kind: e.dir ? 'folder' : 'file', path: e.path })}
        title={e.locked ? 'This belongs to the system and cannot be opened' : e.name}>
        <FileTile name={e.name} dir={e.dir} />
        <span className="file-text">
          <span className="file-name">{e.name}</span>
          <span className="file-meta">{detail} · {timeAgo(e.mtime)}</span>
        </span>
        {e.locked && <LockIcon className="f-lock" width={15} height={15} />}
      </button>
      {!e.locked && (
        <button type="button" className="icon-btn f-get" disabled={busy} data-busy={busy} onClick={() => void files.download(e.path)}
          aria-label={`Download ${e.name}`} title={e.dir ? 'Download as zip' : 'Download'}><DownloadIcon /></button>
      )}
    </li>
  )
}

function Folder({ path, hidden, refresh }: { path: string; hidden: boolean; refresh: string }) {
  const [starting, setStarting] = useState(false)
  const list = useLoaded<FileListing>(`${path}|${hidden}`, () => api.files.list(path, { hidden }))
  const reload = () => list.run(() => api.files.list(path, { hidden }))
  const first = useRef(true)
  useEffect(() => {
    if (first.current) { first.current = false; return }
    const id = setTimeout(() => { if (!starting) void reload() }, 500)
    return () => clearTimeout(id)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refresh])
  if (list.error?.code === 'computer_off' || starting) {
    return <Paused busy={starting} onStart={() => { setStarting(true); void list.run(() => api.files.list(path, { hidden, start: true })).finally(() => setStarting(false)) }} />
  }
  if (list.error) return <Problem error={list.error} onRetry={() => void reload()} />
  if (!list.data) return <ul className="f-list" aria-label="Loading files">{[72, 48, 60, 40].map((w) => <li key={w} className="f-ghost"><i /><b style={{ width: `${w}%` }} /></li>)}</ul>
  if (!list.data.entries.length) {
    return (
      <div className="files-empty" data-testid="files-empty">
        <FolderIcon width={28} height={28} />
        <p>{path ? 'This folder is empty.' : 'No files yet. What the agent saves in its workspace shows up here.'}</p>
      </div>
    )
  }
  return (
    <>
      <ul className="f-list" data-testid="files-list">{list.data.entries.map((e) => <Row key={e.path} e={e} />)}</ul>
      {list.data.truncated && <p className="muted small pad">Showing the first {list.data.entries.length.toLocaleString()} of {list.data.total.toLocaleString()}.</p>}
    </>
  )
}

function File({ path, refresh }: { path: string; refresh: string }) {
  const files = useFiles()
  const file = useLoaded<FilePreview>(path, () => api.files.preview(path))
  const first = useRef(true)
  useEffect(() => {
    if (first.current) { first.current = false; return }
    void file.run(() => api.files.preview(path))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refresh])
  if (file.error?.code === 'computer_off') {
    return <Paused busy={file.busy} onStart={() => void file.run(async () => { await api.files.stat(path, true); return api.files.preview(path) })} />
  }
  if (file.error) return <Problem error={file.error} onRetry={() => void file.run(() => api.files.preview(path))} />
  const f = file.data
  if (!f) return <div className="skeleton pad" aria-label="Loading file"><div className="sk-line w70" /><div className="sk-line w55" /><div className="sk-line w40" /></div>
  const text = f.text ?? ''
  return (
    <div className="f-view" data-testid="file-view" data-kind={f.kind}>
      <p className="file-meta">{formatBytes(f.size)} · changed {timeAgo(f.mtime)}{f.truncated ? ' · only the first 256 KB is shown' : ''}</p>
      {f.kind === 'image' && <img className="f-image" src={`${api.files.url(path, true)}&v=${f.mtime}`} alt={f.name} />}
      {f.kind === 'text' && (extension(f.name) === 'md' ? <Markdown text={text} /> : <CodeBlock code={text} lang={extension(f.name)} />)}
      {f.kind === 'pdf' && <a className="btn" href={api.files.url(path, true)} target="_blank" rel="noopener noreferrer"><OpenIcon /> Open PDF in a new tab</a>}
      {f.kind === 'binary' && (
        <div className="files-empty">
          <FileTile name={f.name} />
          <p>This type of file has no preview.</p>
          <button type="button" className="btn primary" onClick={() => void files.download(path)}>Download</button>
        </div>
      )}
    </div>
  )
}

/** The workspace of the agent's computer: every folder and file, to look at or to take away. */
export function FilesPanel({ refresh, narrow }: { refresh: string; narrow: boolean }) {
  const files = useFiles()
  const [hidden, setHidden] = useState(false)
  const [again, setAgain] = useState(0)
  const panel = useRef<HTMLElement>(null)
  const view = files.view
  const close = files.show
  useEffect(() => {
    const before = document.activeElement as HTMLElement | null
    panel.current?.focus()
    return () => before?.focus?.()
  }, [])
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape' && !e.defaultPrevented && (narrow || panel.current?.contains(document.activeElement))) close(null) }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [close, narrow])
  if (!view) return null
  const folder = view.kind === 'folder' ? view.path : parentOf(view.path)
  const crumbs = folder ? folder.split('/') : []
  const name = view.path.split('/').pop() || 'Files'
  const key = `${refresh}|${again}`
  return (
    <aside className="files" ref={panel} tabIndex={-1} role={narrow ? 'dialog' : 'complementary'} aria-modal={narrow || undefined} aria-label="Workspace files" data-testid="files-panel">
      <div className="files-head">
        {view.path !== '' && (
          <button type="button" className="icon-btn" onClick={() => files.show({ kind: 'folder', path: view.kind === 'file' ? folder : parentOf(folder) })} aria-label="Back" title="Back" data-testid="files-back"><BackIcon /></button>
        )}
        <h2 title={view.path || undefined}>{name}</h2>
        {view.kind === 'folder' && (
          <button type="button" className={`icon-btn${hidden ? ' on' : ''}`} aria-pressed={hidden} onClick={() => setHidden((v) => !v)} aria-label="Show hidden and system files" title="Show hidden and system files"><EyeIcon /></button>
        )}
        <button type="button" className="icon-btn" onClick={() => setAgain((n) => n + 1)} aria-label="Refresh" title="Refresh"><RefreshIcon /></button>
        <button type="button" className="icon-btn" onClick={() => void files.download(view.path)} disabled={files.downloading === view.path} data-busy={files.downloading === view.path}
          aria-label={view.kind === 'file' ? `Download ${name}` : `Download ${view.path ? name : 'everything'} as zip`} title={view.kind === 'file' ? 'Download' : 'Download as zip'} data-testid="files-download"><DownloadIcon /></button>
        <button type="button" className="icon-btn" onClick={() => files.show(null)} aria-label="Close files" title="Close" data-testid="files-close"><CloseIcon /></button>
      </div>
      {folder !== '' && (
        <nav className="crumbs" aria-label="Folder path">
          <button type="button" onClick={() => files.show({ kind: 'folder', path: '' })}>Files</button>
          {crumbs.map((part, i) => {
            const path = crumbs.slice(0, i + 1).join('/')
            const here = view.kind === 'folder' && i === crumbs.length - 1
            return <span key={path}><i aria-hidden="true">/</i>{here ? <b aria-current="page">{part}</b> : <button type="button" onClick={() => files.show({ kind: 'folder', path })}>{part}</button>}</span>
          })}
        </nav>
      )}
      <div className="files-body">
        {view.kind === 'folder' ? <Folder key={view.path} path={view.path} hidden={hidden} refresh={key} /> : <File key={view.path} path={view.path} refresh={key} />}
      </div>
    </aside>
  )
}
