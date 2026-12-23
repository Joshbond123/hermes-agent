import { createContext, useCallback, useContext, useMemo, useState } from 'react'
import { api, ApiError } from './api'

/** What the panel shows: one folder, or one file. Paths are relative to the workspace; '' is its root. */
export type FilesView = { kind: 'folder' | 'file'; path: string }

export interface FilesApi {
  /** null while the panel is closed */
  view: FilesView | null
  show: (view: FilesView | null) => void
  download: (path: string) => Promise<void>
  /** the path being prepared, so its button can say so */
  downloading: string | null
}

const nothing: FilesApi = { view: null, show: () => undefined, download: async () => undefined, downloading: null }
const FilesContext = createContext<FilesApi>(nothing)
export const FilesProvider = FilesContext.Provider
export const useFiles = () => useContext(FilesContext)

export const parentOf = (path: string) => path.split('/').slice(0, -1).join('/')

export function useFilesState(notify: (kind: 'info' | 'error', text: string) => void): FilesApi {
  const [view, show] = useState<FilesView | null>(null)
  const [downloading, setDownloading] = useState<string | null>(null)

  const download = useCallback(async (path: string) => {
    setDownloading(path)
    try {
      // Asked first, so that a missing file or a paused computer is a message here instead of a
      // failed download in the browser's own list.
      const file = await api.files.stat(path).catch((err: unknown) => {
        if (!(err instanceof ApiError) || err.code !== 'computer_off') throw err
        notify('info', 'The computer is paused. Starting it to fetch the file…')
        return api.files.stat(path, true)
      })
      if (file.dir) notify('info', `Packing ${file.name || 'workspace'} as a zip file…`)
      const link = document.createElement('a')
      link.href = api.files.url(path)
      link.download = file.dir ? `${file.name || 'workspace'}.zip` : file.name
      document.body.appendChild(link)
      link.click()
      link.remove()
    } catch (err) {
      notify('error', err instanceof ApiError ? err.message : 'The file could not be downloaded.')
    } finally {
      setDownloading(null)
    }
  }, [notify])

  return useMemo(() => ({ view, show, download, downloading }), [view, download, downloading])
}
