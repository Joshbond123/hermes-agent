import { Component, type ErrorInfo, type ReactNode } from 'react'

const sent = new Set<string>()

/** Tell the server's log what broke, once per distinct error, so a fault on a user's own screen can be traced. */
export function reportError(where: string, error: unknown, stack = ''): void {
  const e = error instanceof Error ? error : new Error(String(error))
  const key = `${where}|${e.message}`
  if (sent.has(key) || sent.size >= 5) return
  sent.add(key)
  console.error(`[${where}]`, e)
  void fetch('/api/client-error', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
    body: JSON.stringify({ where, message: e.message.slice(0, 400), stack: `${(e.stack ?? '').slice(0, 1600)}\n${stack.slice(0, 800)}` }),
  }).catch(() => undefined)
}

interface Props {
  /** The name of this part of the page, as it is written in the server's log. */
  name: string
  children: ReactNode
  /** The part is tried again when this changes (another chat was opened, new data arrived). */
  resetKey?: unknown
  /** What to show instead. Without it: one line and a button. */
  fallback?: (error: Error, retry: () => void) => ReactNode
}

/**
 * Keeps a fault inside the part of the page it happened in. Without this, React removes the whole page
 * and leaves a blank screen when any component fails.
 */
export class Boundary extends Component<Props, { error: Error | null }> {
  state: { error: Error | null } = { error: null }

  static getDerivedStateFromError(error: unknown) {
    return { error: error instanceof Error ? error : new Error(String(error)) }
  }

  componentDidCatch(error: unknown, info: ErrorInfo) {
    reportError(this.props.name, error, info.componentStack ?? '')
  }

  componentDidUpdate(prev: Props) {
    if (this.state.error && prev.resetKey !== this.props.resetKey) this.setState({ error: null })
  }

  retry = () => this.setState({ error: null })

  render() {
    const { error } = this.state
    if (!error) return this.props.children
    if (this.props.fallback) return this.props.fallback(error, this.retry)
    return (
      <div className="notice error part-error" role="alert" data-testid={`part-error-${this.props.name}`}>
        <span>This part of the page could not be shown.</span> <button type="button" className="link" onClick={this.retry}>Try again</button>
      </div>
    )
  }
}

/** The last resort: the page itself failed, so say so and offer a way back instead of a blank screen. */
export function pageFallback(error: Error, retry: () => void) {
  return (
    <main className="login-page" data-testid="page-error">
      <div className="login-card" role="alert">
        <h1>Something went wrong</h1>
        <p className="muted">The page ran into an error. Your chats are safe, and the error was sent to the server log.</p>
        <button type="button" className="btn primary" onClick={() => window.location.reload()}>Reload</button>
        <button type="button" className="link" onClick={() => { window.history.replaceState(null, '', '/'); retry() }}>Open a new chat</button>
        <p className="muted tiny page-error-detail">{error.message.slice(0, 300)}</p>
      </div>
    </main>
  )
}
