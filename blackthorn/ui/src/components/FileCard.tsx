import { useState } from 'react'
import { api } from '../api'
import { useFiles } from '../files'
import type { SharedFile } from '../types'
import { fileKind, formatBytes } from '../util'
import { DownloadIcon, FileIcon, FolderIcon } from './Icons'

/** What is drawn inside the page outline, so a type is recognisable without its colour. */
const MARK: Record<string, string> = {
  red: 'M8.5 13h7M8.5 16.5h4', green: 'M8.5 12.5h7v5h-7zM12 12.5v5M8.5 15h7', blue: 'M8.5 12.5h7M8.5 15h7M8.5 17.5h4',
  amber: 'M10.5 6v1.5M10.5 10v1.5M10.5 14v3.5', violet: 'm8 17.5 3-4 2 2.4 1.2-1.4 2 3', grey: 'm10 12.5-2 2.3 2 2.3M14 12.5l2 2.3-2 2.3',
}
const CODE = /\.(py|js|ts|tsx|jsx|sh|json|ya?ml|html?|css|sql|go|rs|c|cpp|h|java|php|rb|toml|xml|ipynb)$/i
const IMAGE = /\.(png|jpe?g|gif|webp|avif|bmp|svg)$/i
const FAMILY: [RegExp, string][] = [
  [/\.(pdf)$/i, 'red'], [/\.(csv|tsv|xlsx?|ods)$/i, 'green'], [/\.(docx?|md|txt|rtf|odt|log)$/i, 'blue'],
  [/\.(zip|tar|gz|tgz|7z|rar|xz)$/i, 'amber'], [/\.(png|jpe?g|gif|webp|avif|bmp|svg|mp4|mov|webm|mp3|wav)$/i, 'violet'],
]
export const fileFamily = (name: string, dir = false) => (dir ? 'amber' : FAMILY.find(([re]) => re.test(name))?.[1] ?? 'grey')

export function FileTile({ name, dir = false }: { name: string; dir?: boolean }) {
  const family = fileFamily(name, dir)
  const mark = family === 'grey' && !CODE.test(name) ? '' : MARK[family]
  return <span className={`file-tile fam-${family}`} aria-hidden="true">{dir ? <FolderIcon /> : <FileIcon>{mark && <path d={mark} />}</FileIcon>}</span>
}

function Card({ f }: { f: SharedFile }) {
  const files = useFiles()
  const [broken, setBroken] = useState(false)
  const busy = files.downloading === f.path
  const open = () => files.show({ kind: f.dir ? 'folder' : 'file', path: f.path })
  const picture = !f.dir && IMAGE.test(f.name) && f.size < 8 * 1024 * 1024 && !broken
  return (
    <li className={`file-card${picture ? ' has-picture' : ''}`} data-testid="file-card" data-path={f.path}>
      {picture && (
        <button type="button" className="file-picture" onClick={open} aria-label={`Open ${f.name}`}>
          <img src={api.files.url(f.path, true)} alt="" loading="lazy" onError={() => setBroken(true)} />
        </button>
      )}
      <div className="file-row">
        <button type="button" className="file-open" onClick={open} data-testid="file-open">
          <FileTile name={f.name} dir={f.dir} />
          <span className="file-text">
            <span className="file-name">{f.name}</span>
            <span className="file-meta">{fileKind(f.name, f.dir)}{f.dir ? '' : ` · ${formatBytes(f.size)}`}</span>
          </span>
        </button>
        <button type="button" className="icon-btn" onClick={() => void files.download(f.path)} disabled={busy} data-busy={busy}
          aria-label={`Download ${f.name}`} title="Download" data-testid="file-download"><DownloadIcon /></button>
      </div>
    </li>
  )
}

export function FileCards({ files }: { files: SharedFile[] }) {
  return <ul className="file-cards" data-testid="file-cards">{files.map((f) => <Card key={f.path} f={f} />)}</ul>
}
