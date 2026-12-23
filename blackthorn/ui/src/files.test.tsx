import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { FilesPanel } from './components/FilesPanel'
import { MessageView } from './components/Message'
import { FilesProvider, useFiles, useFilesState } from './files'
import { Markdown } from './Markdown'
import type { Message, ToolPart } from './types'
import { formatBytes, timeAgo, workspacePath } from './util'

const now = Math.floor(Date.now() / 1000)
const file = (path: string, more = {}) => ({ path, name: path.split('/').pop()!, dir: false, size: 2048, mtime: now, hidden: false, locked: false, ...more })
let answers: Record<string, unknown>
let asked: string[]
const reply = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

beforeEach(() => {
  asked = []
  answers = {}
  vi.stubGlobal('fetch', vi.fn(async (input: string) => {
    const url = String(input)
    asked.push(url)
    const hit = Object.keys(answers).filter((k) => url.startsWith(k)).sort((a, b) => b.length - a.length)[0]
    const found = hit ? answers[hit] : undefined
    return found instanceof Response ? found.clone() : found ? reply(200, found) : reply(404, { detail: { code: 'file_missing', message: 'That file is no longer there.' } })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const notify = vi.fn()
function Stage({ children }: { children?: React.ReactNode }) {
  const files = useFilesState(notify)
  return <FilesProvider value={files}><Opener />{children}{files.view && <FilesPanel refresh="0" narrow={false} />}</FilesProvider>
}
function Opener() {
  const files = useFiles()
  return <button onClick={() => files.show({ kind: 'folder', path: '' })}>open</button>
}

describe('the files panel', () => {
  it('lists a folder, goes into another, and comes back', async () => {
    answers['/api/computer/files?path='] = { path: '', name: '', entries: [file('reports', { dir: true, items: 1 }), file('privacy', { dir: true, locked: true })], total: 2, truncated: false }
    answers['/api/computer/files?path=reports'] = { path: 'reports', name: 'reports', entries: [file('reports/a.txt')], total: 1, truncated: false }
    render(<Stage />)
    fireEvent.click(screen.getByText('open'))
    await screen.findByText('reports')
    expect(screen.getByText('privacy').closest('button')!.disabled).toBe(true)
    expect(screen.queryByLabelText('Download privacy')).toBeNull()
    fireEvent.click(screen.getByText('reports'))
    await screen.findByText('a.txt')
    fireEvent.click(screen.getByTestId('files-back'))
    await screen.findByText('privacy')
  })

  it('does not start a paused computer until the user asks for it', async () => {
    answers['/api/computer/files?path='] = reply(409, { detail: { code: 'computer_off', message: 'The computer is paused.' } })
    render(<Stage />)
    fireEvent.click(screen.getByText('open'))
    const start = await screen.findByTestId('files-start')
    expect(asked.some((u) => u.includes('start=1'))).toBe(false)
    answers['/api/computer/files?path=&start=1'] = { path: '', name: '', entries: [file('a.txt')], total: 1, truncated: false }
    fireEvent.click(start)
    await screen.findByText('a.txt')
  })

  it('shows the text of a file and never runs what is in it', async () => {
    answers['/api/computer/files/preview?path=page.html'] = { ...file('page.html'), kind: 'text', text: '<img src=x onerror=alert(1)>', truncated: false }
    render(<Stage><Markdown text="[the page](sandbox:/workspace/page.html)" /></Stage>)
    fireEvent.click(screen.getByTestId('file-link'))
    const view = await screen.findByTestId('file-view')
    expect(view.textContent).toContain('<img src=x onerror=alert(1)>')
    expect(view.querySelector('img')).toBeNull()
  })
})

describe('files in an answer', () => {
  const tool = (id: string, files: ToolPart['files']): ToolPart => ({ type: 'tool', id, name: 'share_file', args: '', summary: '', status: 'ok', files })
  const message = (parts: Message['parts']): Message => ({ id: 'm', role: 'assistant', content: 'Done.', parts, status: 'stop' }) as Message
  const show = (m: Message) => render(<Stage><MessageView m={m} live={false} phase={null} isLast busy={false} onRegenerate={() => undefined} /></Stage>)

  it('shows each shared file once, as a card outside the folded steps', () => {
    const { path, name, dir, mtime } = file('report.md')
    show(message([tool('1', [{ path, name, dir, mtime, size: 10 }]), tool('2', [{ path, name, dir, mtime, size: 4096 }]), { type: 'text', text: 'Done.' }]))
    expect(screen.getAllByTestId('file-card')).toHaveLength(1)
    expect(screen.getByTestId('file-card').textContent).toContain('4 KB')
    expect(screen.getByTestId('activity-group').getAttribute('data-open')).toBe('false')
  })

  it('says so when the file is gone, instead of handing the browser an error page', async () => {
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => undefined)
    const { path, name, dir, mtime } = file('gone.txt')
    show(message([tool('1', [{ path, name, dir, mtime, size: 1 }])]))
    fireEvent.click(screen.getByTestId('file-download'))
    await waitFor(() => expect(notify).toHaveBeenCalledWith('error', 'That file is no longer there.'))
    expect(click).not.toHaveBeenCalled()
    answers['/api/computer/files/stat'] = { path, name, dir, mtime, size: 1 }
    fireEvent.click(screen.getByTestId('file-download'))
    await waitFor(() => expect(click).toHaveBeenCalledTimes(1))
    click.mockRestore()
  })
})

describe('file helpers', () => {
  it('recognises only paths inside the workspace', () => {
    expect(workspacePath('sandbox:/workspace/a%20b.txt')).toBe('a b.txt')
    expect(workspacePath('/workspace/reports/x.md')).toBe('reports/x.md')
    for (const other of ['https://a.b/workspace/x', '/etc/passwd', 'javascript:alert(1)', '/workspace/', undefined]) expect(workspacePath(other)).toBeNull()
  })
  it('writes sizes and times for people', () => {
    expect(formatBytes(12)).toBe('12 B'); expect(formatBytes(2048)).toBe('2 KB')
    expect(timeAgo(now - 5)).toBe('just now'); expect(timeAgo(now - 7200)).toBe('2 h ago')
  })
})
