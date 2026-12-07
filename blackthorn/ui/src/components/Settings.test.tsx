// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SettingsDialog } from './Settings'
import { api } from '../api'

vi.mock('../api', async (importOriginal) => {
  const original = await importOriginal<typeof import('../api')>()
  return {
    ...original,
    api: {
      ...original.api,
      auth: { ...original.api.auth, reset: vi.fn() },
      inferway: { keys: vi.fn(), add: vi.fn(), remove: vi.fn() },
    },
  }
})
afterEach(() => { cleanup(); vi.clearAllMocks() })

const setup = () => render(<SettingsDialog theme="system" onTheme={vi.fn()} onClose={vi.fn()} onPromptSaved={vi.fn()} />)
const fill = (confirmation: string) => {
  fireEvent.change(screen.getByLabelText('Current password'), { target: { value: 'old-password-123456' } })
  fireEvent.change(screen.getByLabelText('New password (16+ characters)'), { target: { value: 'a-strong-new-password-123456' } })
  fireEvent.change(screen.getByLabelText('Confirm new password'), { target: { value: confirmation } })
  fireEvent.click(screen.getByRole('button', { name: 'Change password' }))
}

describe('password settings', () => {
  it('prevents mismatched confirmation without sending a credential', () => {
    setup(); fill('different-password-123456')
    expect(screen.getByRole('status').textContent).toContain('do not match')
    expect(api.auth.reset).not.toHaveBeenCalled()
  })
  it('changes the password and clears secret fields only after server success', async () => {
    vi.mocked(api.auth.reset).mockResolvedValue({ ok: true })
    setup(); fill('a-strong-new-password-123456')
    await waitFor(() => expect(api.auth.reset).toHaveBeenCalledWith('old-password-123456', 'a-strong-new-password-123456'))
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('Password changed'))
    expect((screen.getByLabelText('Current password') as HTMLInputElement).value).toBe('')
    expect((screen.getByLabelText('Confirm new password') as HTMLInputElement).value).toBe('')
  })
  it('keeps fields and reports errors when the server rejects the change', async () => {
    vi.mocked(api.auth.reset).mockRejectedValue(new Error('storage failed'))
    setup(); fill('a-strong-new-password-123456')
    await waitFor(() => expect(screen.getByRole('status').textContent).toContain('Could not change password'))
    expect((screen.getByLabelText('New password (16+ characters)') as HTMLInputElement).value).toBe('a-strong-new-password-123456')
  })
})

const envKey = { id: 'key-env', label: 'inferway_live_e…0001', source: 'environment' as const }
const savedKey = { id: 'key-saved', label: 'inferway_live_s…0002', source: 'settings' as const }
const savedKey2 = { id: 'key-saved2', label: 'inferway_live_t…0003', source: 'settings' as const }

describe('Inferway API keys', () => {
  beforeEach(() => {
    vi.mocked(api.inferway.keys).mockReset()
    vi.mocked(api.inferway.add).mockReset()
    vi.mocked(api.inferway.remove).mockReset()
  })
  it('lists the keys by masked label, marks the one in use, and offers Remove only for keys added here', async () => {
    vi.mocked(api.inferway.keys).mockResolvedValue({ keys: [savedKey, envKey], active: 'key-saved', rotation: 'on-failure' })
    setup()
    const rows = await screen.findAllByTestId('inferway-key')
    expect(rows.map((r) => r.getAttribute('data-source'))).toEqual(['settings', 'environment'])
    expect(rows[0].textContent).toContain('inferway_live_s…0002')
    expect(screen.getByTestId('inferway-key-active').textContent).toBe('in use')
    expect(screen.getAllByRole('button', { name: /^Remove key / })).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Remove key inferway_live_s…0002' })).toBeTruthy()
  })
  it('adds a trimmed key, clears the field, and reloads the list', async () => {
    vi.mocked(api.inferway.keys)
      .mockResolvedValueOnce({ keys: [envKey], active: 'key-env', rotation: 'on-failure' })
      .mockResolvedValue({ keys: [savedKey, envKey], active: 'key-env', rotation: 'on-failure' })
    vi.mocked(api.inferway.add).mockResolvedValue({ ok: true, added: true, total: 1 })
    setup()
    const input = (await screen.findByTestId('inferway-key-input')) as HTMLInputElement
    fireEvent.change(input, { target: { value: '  inferway_live_savedkey_00000002  ' } })
    fireEvent.click(screen.getByTestId('inferway-key-add'))
    await waitFor(() => expect(api.inferway.add).toHaveBeenCalledWith('inferway_live_savedkey_00000002'))
    await waitFor(() => expect(screen.getAllByTestId('inferway-key')).toHaveLength(2))
    expect(input.value).toBe('')
    expect(screen.getByTestId('inferway-key-status').textContent).toContain('Key saved')
    expect(api.inferway.keys).toHaveBeenCalledTimes(2)
  })
  it('removes a key added here and reloads the list', async () => {
    vi.mocked(api.inferway.keys)
      .mockResolvedValueOnce({ keys: [savedKey2, savedKey, envKey], active: 'key-env', rotation: 'on-failure' })
      .mockResolvedValue({ keys: [savedKey, envKey], active: 'key-env', rotation: 'on-failure' })
    vi.mocked(api.inferway.remove).mockResolvedValue({ ok: true, total: 1 })
    setup()
    fireEvent.click(await screen.findByRole('button', { name: 'Remove key inferway_live_t…0003' }))
    await waitFor(() => expect(api.inferway.remove).toHaveBeenCalledWith('key-saved2'))
    await waitFor(() => expect(screen.getAllByTestId('inferway-key')).toHaveLength(2))
    expect(screen.getByTestId('inferway-key-status').textContent).toBe('Key removed.')
  })
  it('reports the server error and keeps the typed key', async () => {
    vi.mocked(api.inferway.keys).mockResolvedValue({ keys: [], active: '', rotation: 'on-failure' })
    vi.mocked(api.inferway.add).mockRejectedValue(new Error('storage unavailable'))
    setup()
    const input = (await screen.findByTestId('inferway-key-input')) as HTMLInputElement
    fireEvent.change(input, { target: { value: 'inferway_live_savedkey_00000002' } })
    fireEvent.click(screen.getByTestId('inferway-key-add'))
    await waitFor(() => expect(screen.getByTestId('inferway-key-error').textContent).toContain('Could not add the key'))
    expect(input.value).toBe('inferway_live_savedkey_00000002')
    expect(screen.getByTestId('inferway-key-empty').textContent).toContain('No Inferway keys yet')
  })
  it('will not send a key that is too short to be one', async () => {
    vi.mocked(api.inferway.keys).mockResolvedValue({ keys: [], active: '', rotation: 'on-failure' })
    setup()
    const input = (await screen.findByTestId('inferway-key-input')) as HTMLInputElement
    fireEvent.change(input, { target: { value: 'short' } })
    expect((screen.getByTestId('inferway-key-add') as HTMLButtonElement).disabled).toBe(true)
    expect(api.inferway.add).not.toHaveBeenCalled()
  })
})
