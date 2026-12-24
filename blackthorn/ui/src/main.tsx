import './compat'
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { Boundary, pageFallback, reportError } from './Boundary'
import { LoginGate } from './LoginGate'
import './styles.css'

// Faults outside of React's drawing (an event handler, a promise) do not blank the page, but they are worth a line in the log.
window.addEventListener('error', (e) => { if (e.error) reportError('window', e.error) })
window.addEventListener('unhandledrejection', (e) => reportError('promise', e.reason))

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Boundary name="page" fallback={pageFallback}><LoginGate><App /></LoginGate></Boundary>
  </StrictMode>,
)
