import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { ChatState } from '../state'
import { Boundary } from '../Boundary'
import { ArrowDownIcon } from './Icons'
import { MessageView, PlainMessage } from './Message'

const IDEAS = [
  ['Research a topic', 'Research this topic, check the sources, and give me a report as a Markdown file: '],
  ['Work with a data file', 'Read the CSV file I attached, clean it, and give me a summary and the cleaned file.'],
  ['Write and run a script', 'Write a Python script, run it to make sure it works, and share the file. It should: '],
  ['Look into a domain', 'Collect the public information about this domain and summarise it: '],
] as const

/** Follow the stream unless the reader scrolled up; never fight a person who is reading. */
export function Chat({ chat, onRegenerate, onRetryLoad, onSuggest }: {
  chat: ChatState; onRegenerate: () => void; onRetryLoad: () => void; onSuggest: (text: string) => void
}) {
  const scroller = useRef<HTMLDivElement>(null)
  const stick = useRef(true)
  const [away, setAway] = useState(false)

  const reduced = typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
  const toBottom = useCallback((smooth = false) => {
    const el = scroller.current
    if (el) el.scrollTo({ top: el.scrollHeight, behavior: smooth && !reduced ? 'smooth' : 'auto' })
  }, [reduced])
  const onScroll = () => {
    const el = scroller.current
    if (!el) return
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < 120
    stick.current = near
    setAway(!near)
  }
  // Follow the stream. Runs after every paint of new tokens without a layout thrash: the scroll is
  // instant (not smooth) while streaming so text never appears to slide under the reader.
  useLayoutEffect(() => { if (stick.current) toBottom() })
  useEffect(() => { stick.current = true; setAway(false); toBottom() }, [chat.sessionId, toBottom])
  // Leaving the tab and coming back should re-anchor to the live end of the conversation.
  useEffect(() => {
    const onVisible = () => { if (document.visibilityState === 'visible' && stick.current) toBottom() }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [toBottom])

  const last = chat.messages[chat.messages.length - 1]
  const live = chat.run !== null
  return (
    <div className="chat" ref={scroller} onScroll={onScroll} data-testid="chat-scroll">
      <div className="thread" role="log" aria-live="polite" aria-relevant="additions text" data-testid="thread">
        {chat.loading && (
          <div className="skeleton" data-testid="loading-chat" aria-label="Loading conversation">
            <div className="sk-line w40" /><div className="sk-block" /><div className="sk-line w70" /><div className="sk-line w55" />
          </div>
        )}
        {chat.loadError && (
          <div className="notice error center-box" role="alert">
            <span>{chat.loadError}</span> <button type="button" className="link" onClick={onRetryLoad}>Retry</button>
          </div>
        )}
        {!chat.loading && !chat.loadError && chat.messages.length === 0 && (
          <div className="empty" data-testid="empty-state">
            <h2>How can I help?</h2>
            <ul className="ideas">{IDEAS.map(([name, text]) => <li key={name}><button type="button" onClick={() => onSuggest(text)}>{name}</button></li>)}</ul>
          </div>
        )}
        {chat.messages.map((m) => (
          <Boundary key={m.id} name="message" resetKey={m} fallback={(_, retry) => <PlainMessage m={m} onRetry={retry} />}>
            <MessageView
              m={m}
              live={live && chat.run?.assistantId === m.id}
              phase={chat.run?.assistantId === m.id ? chat.run.phase : null}
              isLast={m === last}
              busy={live}
              onRegenerate={onRegenerate}
            />
          </Boundary>
        ))}
      </div>
      {away && (
        <button type="button" className="jump" onClick={() => { stick.current = true; toBottom(true); setAway(false) }} aria-label="Go to the latest message" title="Latest" data-testid="jump-latest">
          <ArrowDownIcon />
        </button>
      )}
    </div>
  )
}
