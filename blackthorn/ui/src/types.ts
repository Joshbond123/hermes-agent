export type Status = 'streaming' | 'stop' | 'length' | 'cancelled' | 'error' | 'interrupted' | ''

export interface TextPart { type: 'text'; text: string; role?: 'answer' | 'update' }
export interface Source { title: string; url: string; domain: string; snippet?: string }
/** A file or folder of the computer's workspace that the agent handed to the user. */
export interface SharedFile { path: string; name: string; size: number; dir: boolean; mtime: number }
export interface FileEntry { path: string; name: string; dir: boolean; size: number; mtime: number; hidden: boolean; locked: boolean; items?: number }
export interface FileListing { path: string; name: string; entries: FileEntry[]; total: number; truncated: boolean }
export interface FilePreview extends SharedFile { kind: 'text' | 'image' | 'pdf' | 'binary'; text: string | null; truncated: boolean }

export interface ToolPart {
  type: 'tool'
  id: string
  name: string
  status: 'running' | 'ok' | 'error' | 'cancelled'
  /** what the tool was asked to do (redacted): command, query, path, url */
  args: string
  /** what it returned (redacted, short) */
  summary: string
  step?: number
  duration_ms?: number
  output?: string
  sources?: Source[]
  /** short human summary of what a web search found (not just URLs) */
  answer?: string
  files?: SharedFile[]
  error?: string
  exit_code?: number
  /** epoch ms when the run started this tool (live elapsed display) */
  startedAt?: number
  /** seconds the server reports the tool has been running (progress heartbeat) */
  elapsed_s?: number
}
export type Part = TextPart | ToolPart

export interface RunError { code: string; message: string; retryable?: boolean }
export interface Notice { level: 'info' | 'warn' | 'error'; text: string }
export interface MessageMeta {
  model?: string
  duration_ms?: number
  first_token_ms?: number | null
  steps?: number
  tool_calls?: number
  error?: RunError
  usage?: { prompt: number; completion: number }
}
export interface AttachmentInfo { name: string; chars: number; workspace_path?: string | null }

export interface Message {
  id: string
  seq?: number
  role: 'user' | 'assistant'
  parts: Part[]
  content: string
  status: Status
  created_at?: number
  meta?: MessageMeta
  attachments?: AttachmentInfo[]
  notices?: Notice[]
  thinkingSince?: number | null
  error?: RunError
}

export interface Session {
  id: string
  title: string
  pinned: boolean
  archived: boolean
  created_at?: number
  updated_at?: number
  message_count: number
  /** the model this conversation is answered by (empty means the server default) */
  model?: string
}

export type ComputerState = 'ON' | 'OFF' | 'STARTING' | 'STOPPING' | 'ERROR' | 'BLOCKED'

/** What the privacy layer reports for the computer (measured inside the sandbox). */
export interface PrivacyComponent {
  name: string
  status: string
  detail: string
}

export interface PrivacyVerification {
  ok?: boolean
  passed?: boolean
  same_boot?: boolean
  fresh?: boolean
  age_s?: number
  at?: number
  boot_id?: string
}

export interface PrivacyStatus {
  configured?: boolean
  applied?: boolean
  mode?: 'vpn' | 'vpn+tor' | 'direct' | 'none'
  /** false means the owner selected direct networking; no privacy verdict is implied. */
  privacy_required?: boolean
  privacy_enabled?: boolean
  network_mode?: 'direct' | 'vpn' | 'vpn+tor'
  direct_network?: boolean
  root_ready?: boolean
  root_scope?: 'sandbox'
  tor_role?: 'exit' | 'dns'
  kill_switch?: boolean
  wireproxy?: 'up' | 'down'
  tor?: 'up' | 'down'
  privoxy?: 'up' | 'down'
  exit_ip?: string
  tor_exit_ip?: string
  dns?: string
  boot_id?: string
  endpoint?: string
  applied_at?: number
  /** a fresh, passing leak probe exists for this boot; the only source of "active" */
  verified?: boolean
  /** applied AND verified AND liveness ok; the computer is usable only when true */
  ready?: boolean
  /** the leak probe's own verdict, as returned by /api/computer/privacy/verify */
  ok?: boolean
  passed?: boolean
  skipped?: boolean
  direct_egress?: string
  vpn_exit_ip?: string
  tor_confirmed?: boolean
  dns_resolver_ip?: string
  dns_tunneled?: boolean
  ipv6_egress?: string
  kill_switch_failover?: string
  webrtc?: string
  at?: number
  verification?: PrivacyVerification
  components?: PrivacyComponent[]
  findings?: string[]
  privacy_ready?: boolean
  local_ready?: boolean
  external_ready?: boolean
  external_blocked?: boolean
  privacy_blocked?: boolean
  blocked?: boolean
  stale?: boolean
  last_verified?: number
  error?: string
  profile?: { configured: boolean; mode: string; kill_switch: boolean; endpoint: string; private_key_set: boolean }
}

export interface ComputerStatus {
  state: ComputerState | string
  name: string
  sandbox?: string
  error: string
  agent_using: boolean
  agent_connected?: boolean
  runs_active?: number
  idle_seconds: number
  idle_stop_seconds: number
  idle_stop_hours?: number
  last_activity?: string
  workspace: string
  provider: string
  agent_server?: string
  boot?: string
  privacy?: PrivacyStatus
  privacy_required?: boolean
  privacy_enabled?: boolean
  network_mode?: 'direct' | 'vpn' | 'vpn+tor'
  privacy_ready?: boolean
  privacy_verified?: boolean
  root_ready?: boolean
  root_scope?: 'sandbox'
  privacy_reason?: string
  privacy_checked_at?: number
  local_ready?: boolean
  external_ready?: boolean
  external_blocked?: boolean
  privacy_blocked?: boolean
  blocked?: boolean
  checkpoint?: { enabled?: boolean; last?: { ok?: boolean; at?: number; bytes?: number } }
}

export interface ComputerUsage {
  provider: string
  state: ComputerState | string
  running: boolean
  agent_using: boolean
  agent_connected: boolean
  sandbox: string
  hours_used: number
  usage_source: string
  idle_stop_seconds?: number
  idle_stop_hours?: number
  month: string
  updated_at: number
}

export interface VersionInfo {
  version: string
  commit: string
  ui?: { hash?: string }
  integrity?: { drift?: string[]; checked?: number }
  overlay?: { active: boolean; disabled: boolean; stamp: string | null }
}

// ---- server-sent events ------------------------------------------------------------------------------------
interface Base { seq: number }
export type ServerEvent =
  | (Base & { type: 'run.start'; run_id: string; session_id: string; assistant_id: string; user_id?: string | null; model: string; session: Session; created: boolean })
  | (Base & { type: 'thinking'; state: 'start' | 'end'; ms?: number })
  | (Base & { type: 'text.delta'; text: string })
  | (Base & { type: 'tool.start'; id: string; name: string; summary: string; step?: number })
  | (Base & { type: 'tool.progress'; id: string; name: string; elapsed_s: number; step?: number })
  | (Base & { type: 'tool.end'; id: string; name: string; status: 'ok' | 'error'; summary: string; duration_ms: number; error?: string | null; output?: string | null; sources?: Source[] | null; answer?: string | null; files?: SharedFile[] | null; exit_code?: number | null; truncated?: boolean })
  | (Base & { type: 'notice'; level: 'info' | 'warn' | 'error'; text: string })
  | (Base & { type: 'internal.compaction'; stage: string; count?: number })
  | (Base & { type: 'internal.context'; window: number; budget: number })
  | (Base & { type: 'text.role'; role: 'answer' | 'update' })
  | (Base & ({ type: 'error' } & RunError))
  | (Base & { type: 'run.end'; status: Status; model?: string; finish_reason?: string | null; duration_ms: number; first_token_ms?: number | null; message_id: string; session_id: string; steps: number; tool_calls: number; usage?: { prompt: number; completion: number }; saved?: boolean })

/** One Inferway API key as the server shows it: a public id and a masked label, never the key. */
export type InferwayKey = { id: string; label: string; source: 'settings' | 'environment' }
export type InferwayKeys = { keys: InferwayKey[]; active: string; rotation: 'on-failure' }

/** One GroqCloud API key as the server shows it: a public id, a masked label and its health. Never the key. */
export type GroqKey = { id: string; label: string; source: 'settings' | 'environment'; state: 'in_use' | 'ready' | 'benched'; retry_in_s?: number }
export type GroqKeys = {
  keys: GroqKey[]; active: string; rotation: 'on-failure'; provider: string; model: string
  reasoning_effort: 'low' | 'medium' | 'high'; reasoning_efforts: string[]
}
export type GroqKeyTest = { ok: boolean; latency_ms: number; model?: string; provider?: string; error?: string; code?: string; status?: number }

/** Abliterator and APIsFreeLLM: one row per provider, keys by public id only (never the key). */
export type ProviderKey = { id: string; label: string; source: 'settings' | 'environment' }
export type ProviderInfo = {
  id: 'abliterator' | 'freellm'; label: string; model: string; base_url: string
  anonymous: boolean; available: boolean; reason: string; tools: boolean
  keys: ProviderKey[]; key_source: 'settings+environment' | 'settings' | 'environment' | 'none'
}
export type ProviderTest = { ok: boolean; latency_ms: number; model?: string; sample?: string; anonymous?: boolean
  error?: string; code?: string; status?: number }
export type ProviderModel = { id: string; label?: string; count?: number; queued?: number; performance?: number }
export type ProviderModels = { ok: boolean; models: ProviderModel[]; error?: string; checked_at?: number }
