import type { ColabView } from '../colab'
import type { ComputerView } from '../computer'
import type { KaggleView } from '../kaggle'
import type { ModelsView } from '../models'
import { ComputerButton, ComputerPanel, PrivacyButton } from './ComputerPanel'
import { GpuPanel } from './GpuPanel'
import { useFiles } from '../files'
import { ComposeIcon, FolderIcon, MenuIcon } from './Icons'
import { ModelPicker } from './ModelPicker'

export function Header({ title, sidebarOpen, onToggleSidebar, onNew, computer, computerOpen, onToggleComputer, onCloseComputer,
  models, modelOpen, onToggleModels, onChooseModel, onCloseModels,
  kaggle, colab, gpuOpen, onToggleGpu, onCloseGpu }: {
  title: string
  sidebarOpen: boolean
  onToggleSidebar: () => void
  onNew: () => void
  computer: ComputerView
  computerOpen: boolean
  onToggleComputer: () => void
  onCloseComputer: () => void
  models: ModelsView
  modelOpen: boolean
  onToggleModels: () => void
  onChooseModel: (id: string) => void
  onCloseModels: () => void
  kaggle: KaggleView
  colab?: ColabView
  gpuOpen: boolean
  onToggleGpu: () => void
  onCloseGpu: () => void
}) {
  const files = useFiles()
  return (
    <header className="header" data-testid="header">
      <button type="button" className="icon-btn" onClick={onToggleSidebar} aria-label={sidebarOpen ? 'Close sidebar' : 'Open sidebar'} aria-expanded={sidebarOpen} aria-controls="sidebar" data-testid="sidebar-toggle"><MenuIcon /></button>
      {!sidebarOpen && <button type="button" className="icon-btn" onClick={onNew} aria-label="New chat" title="New chat" data-testid="new-chat-header"><ComposeIcon /></button>}
      <ModelPicker models={models} open={modelOpen} onToggle={onToggleModels} onChoose={onChooseModel} onClose={onCloseModels} />
      <h1 className="title" data-testid="chat-title" title={title}>{title || 'New chat'}</h1>
      <div className="header-actions">
        <GpuPanel kaggle={kaggle} colab={colab} open={gpuOpen} onToggle={onToggleGpu} onClose={onCloseGpu} />
        <PrivacyButton computer={computer} />
        <div className="rel">
          <ComputerButton computer={computer} open={computerOpen} onToggle={onToggleComputer} />
          {computerOpen && <ComputerPanel computer={computer} onClose={onCloseComputer} />}
        </div>
        <button type="button" className={`cs-btn files-btn${files.view ? ' open' : ''}`} onClick={() => files.show(files.view ? null : { kind: 'folder', path: '' })}
          aria-label="Files" aria-expanded={files.view !== null} title="Files in the workspace" data-testid="files-button"><FolderIcon /><span className="cs-label">Files</span></button>
      </div>
    </header>
  )
}
