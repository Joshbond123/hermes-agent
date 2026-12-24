/**
 * What an older or restricted browser is missing, added before anything else runs.
 *
 * The build translates new syntax but adds no functions, so one missing function is an exception while
 * the chat is drawn: the sign-in succeeds, the chat appears, and the page is empty.
 */
const define = (on: object, name: string, value: unknown) => {
  if (!(name in on) || (on as Record<string, unknown>)[name] == null) Object.defineProperty(on, name, { value, configurable: true, writable: true })
}

function at(this: ArrayLike<unknown>, index: number) {
  const i = Math.trunc(index) || 0
  return this[i < 0 ? this.length + i : i]
}

export function install(): void {
  define(Object, 'hasOwn', (o: object, key: PropertyKey) => Object.prototype.hasOwnProperty.call(o, key))
  define(Array.prototype, 'at', at)
  define(String.prototype, 'at', at)
  define(AbortSignal, 'timeout', (ms: number) => {
    const c = new AbortController()
    const late = new Error('signal timed out')
    late.name = 'TimeoutError'
    setTimeout(() => c.abort(late), ms)
    return c.signal
  })
  // A media query only had addListener before 2020 (Safari 13).
  if (typeof MediaQueryList !== 'undefined') {
    type Old = MediaQueryList & { addListener(fn: unknown): void; removeListener(fn: unknown): void }
    define(MediaQueryList.prototype, 'addEventListener', function (this: Old, _: string, fn: unknown) { this.addListener(fn) })
    define(MediaQueryList.prototype, 'removeEventListener', function (this: Old, _: string, fn: unknown) { this.removeListener(fn) })
  }
}

install()
