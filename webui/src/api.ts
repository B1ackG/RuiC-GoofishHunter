/** 与 hunter/web/app.py 的 JSON 契约一一对应。字段名照抄后端，不另造。 */

export class ApiError extends Error {
  status: number

  constructor(message: string, status: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  let response: Response
  try {
    response = await fetch(`/api${path}`, {
      ...init,
      headers: {
        Accept: 'application/json',
        ...(init.body ? { 'Content-Type': 'application/json' } : {}),
      },
    })
  } catch (error) {
    if ((error as Error).name === 'AbortError') throw error
    throw new ApiError('连不上本地服务：确认 hunter 已经在 127.0.0.1:3000 跑起来。', 0)
  }

  if (!response.ok) {
    let message = `请求失败（HTTP ${response.status}）`
    try {
      const body = (await response.json()) as { detail?: unknown }
      if (typeof body.detail === 'string') message = body.detail
      else if (body.detail) message = JSON.stringify(body.detail)
    } catch {
      // 响应不是 JSON，保留状态码信息
    }
    throw new ApiError(message, response.status)
  }

  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { signal })
}

function send<T>(path: string, method: 'POST' | 'PUT' | 'PATCH' | 'DELETE', body?: unknown): Promise<T> {
  return request<T>(path, {
    method,
    body: body === undefined ? undefined : JSON.stringify(body),
  })
}

function query(params: Record<string, string | number | null | undefined>): string {
  const search = new URLSearchParams()
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === '') continue
    search.set(key, String(value))
  }
  const text = search.toString()
  return text ? `?${text}` : ''
}

// --------------------------------------------------------------------------- 基础类型

export type FeedbackValue = '' | 'good' | 'bad' | 'deal'
export type ScoreTone = 'red' | 'jade' | 'ochre' | 'muted'

export interface RunRow {
  id: number
  watch_id: number | null
  watch_name: string | null
  keyword: string | null
  started_at: string
  finished_at: string | null
  found: number | null
  new_items: number | null
  scored: number | null
  alerted: number | null
  status: string
  error: string | null
  stats?: Record<string, unknown>
}

export interface TrendPoint {
  day: string
  n: number
  avg_price: number | null
  min_price: number | null
}

export interface WatchInput {
  name: string
  keyword: string
  sort: string
  pages: number
  personal_only: boolean
  free_shipping: boolean
  min_price: number | null
  max_price: number | null
  min_score: number
  interval_sec: number
  use_llm: boolean
  notify: boolean
  note: string
  ai_criteria: string
}

export interface Watch extends WatchInput {
  id: number
  account_id: number | null
  page_size: number
  enabled: boolean
  created_at: string
  last_run_at: string | null
  next_run_at: string | null
  item_count?: number
  last_run?: RunRow | null
  /** PATCH 改关键词后返回：从本关注移除的旧商品数量 */
  pruned?: {
    removed: number
    removed_links: number
    deleted_items: number
    kept_shared: number
  }
}

export interface LlmResult {
  confidence?: number
  ai_delta?: number | null
  ai_delta_base?: number | null
  hard?: boolean
  attr_match?: 'ok' | 'absent' | 'conflict' | 'miss' | string
  attr_note?: string
  ai_score?: number | null
  /** 一手折扣修正前的模型原始加减分 */
  ai_score_base?: number | null
  /** 模型认出的型号（品牌+系列+代数+存储配置） */
  product_model?: string | null
  product_model_confidence?: number | null
  product_year?: number | null
  /** 同配置全新整机参考价 */
  retail_price?: number | null
  retail_price_basis?: string
  /** field = 模型直接填的数字；basis = 从口径文字里兜底提取；web = 联网查价 */
  retail_price_source?: 'field' | 'basis' | 'web' | 'none' | string
  retail_confidence?: number | null
  /** 联网查价的最可靠结果链接 */
  retail_price_url?: string
  /** (一手价 - 现价) / 一手价；负值表示标价高于全新价 */
  retail_discount_pct?: number | null
  /** 一手折扣对 AI 分的修正，-6 ~ +6 */
  retail_bonus?: number | null
  retail_used?: boolean
  retail_note?: string
  condition?: string
  image_findings?: string[]
  reply_analysis?: string
  missing_info?: string[]
  risks?: string[]
  ask_seller?: string
  summary?: string
  model?: string
  prompt_version?: string
  invalid_verdict?: string
  images_used?: number
  vision_fallback?: boolean
  vision_error?: string
  error?: string
}

export interface Followup {
  id: number
  item_id: string
  watch_id: number | null
  role: 'seller' | 'ai' | string
  text: string
  payload: LlmResult
  created_at: string
}

export interface ItemRow {
  item_id: string
  title: string
  price: number | null
  price_display: string | null
  original_price: number | null
  area: string | null
  seller_id: string | null
  seller_nick: string | null
  publish_at: string | null
  first_seen_at: string
  last_seen_at: string | null
  pics_json: string[] | null
  tags_json: string[] | null
  labels_json: Record<string, string> | null
  spec_key: string | null
  want_cnt: number | null
  transport_fee: number | null
  status: string | null
  link: string | null
  sold_at?: string | null
  sold_reason?: string | null
  sold_source?: 'auto' | 'manual' | 'feedback' | null
  status_checked_at?: string | null
  feedback: FeedbackValue | null
  feedback_note: string | null
  desc?: string | null
  score?: number | null
  verdict?: string | null
  discount_pct?: number | null
  market_median?: number | null
  market_p25?: number | null
  market_p75?: number | null
  market_basis?: string | null
  market_count?: number | null
  flags_json?: string[] | null
  reasons_json?: string[] | null
  breakdown_json?: Record<string, number> | null
  llm?: LlmResult | null
  llm_verdict?: string | null
  llm_confidence?: number | null
  llm_ai_score?: number | null
  llm_stale?: boolean
  llm_at?: string | null
  llm_error?: string | null
  match_state?: string | null
  score_watch?: number | null
}

export interface ScoreRecord {
  item_id: string
  watch_id: number
  score: number
  verdict: string
  market_median: number | null
  market_p25: number | null
  market_p75: number | null
  market_min: number | null
  market_max: number | null
  market_basis: string | null
  market_count: number | null
  discount_pct: number | null
  spec_key: string | null
  breakdown_json: Record<string, number> | null
  flags_json: string[] | null
  reasons_json: string[] | null
  llm_json: string | null
  llm: LlmResult | null
  llm_verdict?: string | null
  llm_confidence?: number | null
  llm_ai_score?: number | null
  match_state?: string | null
  llm_stale?: boolean
  llm_at?: string | null
  llm_error?: string | null
  scored_at: string
}

export interface Snapshot {
  price: number
  want_cnt: number | null
  seen_at: string
}

export interface Seller {
  seller_id: string
  nick: string | null
  city: string | null
  reg_days: number | null
  item_count: number | null
  sold_count: number | null
  credit_level: number | null
  credit_text: string | null
  zhima: number | boolean | null
  real_name: number | boolean | null
  reply_ratio: number | null
  good_ratio: number | null
  rate_total: number | null
  tags: string[] | null
  tags_json: string | null
  raw_json: string | null
  fetched_at: string
}

export interface ItemDetailPayload {
  item: ItemRow
  scores: ScoreRecord[]
  selected_score: ScoreRecord | null
  snapshots: Snapshot[]
  seller: Seller | null
  messages?: MessageRecord[]
  followups?: Followup[]
  market?: MarketSummary | null
  price_track?: PriceTrack | null
  competitors?: Competitor[]
  prompt_version?: string
}

export interface MarketSummary {
  count: number | null
  median: number | null
  p25: number | null
  p75: number | null
  min: number | null
  max: number | null
  basis: string
}

export interface PriceTrackPoint {
  day: string
  price: number
}

export interface PriceTrack {
  samples: number
  first_price?: number
  current_price?: number
  min_price?: number
  max_price?: number
  drop_count?: number
  rise_count?: number
  list_days?: number
  want_from?: number | null
  want_to?: number | null
  points?: PriceTrackPoint[]
}

export interface Competitor {
  item_id: string
  title: string
  price: number | null
  spec_key?: string | null
  labels?: Record<string, string> | null
  seller_nick?: string | null
  want_cnt?: number | null
  publish_at?: string | null
}

export interface MessageRecord {
  id: number
  item_id: string
  text: string
  status: 'sent' | 'unconfirmed' | 'failed' | 'blocked' | string
  reason: string | null
  created_at: string
  mode: string | null
  screenshot: string | null
}

export interface ContactResult {
  ok: boolean
  code?: string
  error?: string
  duplicate?: boolean
  message_id?: number | null
  message?: MessageRecord
}

export interface ChatMessage {
  id: number
  item_id: string
  seller_id: string
  seller_nick: string | null
  account: string
  direction: 'seller' | 'me' | 'system'
  role: 'observed' | 'suggestion'
  text: string
  state: string
  reply_to: number | null
  model: string | null
  created_at: string
  raw?: Record<string, unknown>
}

export interface ChatConversation {
  item_id: string
  seller_id: string
  seller_nick: string | null
  title: string | null
  link: string | null
  last_at: string
  last_text: string
  last_direction: string
  new_count: number
  contacted: boolean
}

export interface ChatConversationsResult {
  items: ChatConversation[]
  unseen: number
  monitor_enabled: boolean
  auto_suggest: boolean
  contact_enabled: boolean
  auto_send_enabled: boolean
}

export interface ChatMessagesResult {
  item: ItemRow
  messages: ChatMessage[]
  audit: MessageRecord[]
}

export interface ChatSuggestResult {
  ok: boolean
  suggestion_id: number | null
  text: string
}

export interface AutoSendPreviewItem {
  item_id: string
  title: string
  price: number | null
  seller_id: string
  seller_nick: string | null
  score: number
  llm_verdict: string | null
  greeting: string | null
}

export interface Overview {
  total_items: number
  active_items?: number
  sold_items?: number
  today_items: number
  today_runs: number
  alerts_today: number
  avg_score: number | null
  active_watches: number
  by_verdict: Record<string, number>
  last_run: { started_at: string; status: string } | null
  best: { title: string; price: number | null; score: number } | null
  trend: TrendPoint[]
  top: ItemRow[]
}

export interface PreviewItem {
  item_id: string
  title: string
  price: number | null
  price_display?: string
  area?: string
  seller_nick?: string
  publish_at?: string | null
  pic?: string
  pics?: string[]
  tags?: string[]
  want_cnt?: number | null
  link?: string
}

export interface PreviewResult {
  count: number
  median: number | null
  minimum: number | null
  maximum: number | null
  filter: string
  search_text?: string
  attributes?: string[]
  items: PreviewItem[]
}

export interface Account {
  id: number
  name: string
  profile_dir: string
  status: string
  last_ok_at: string | null
  last_error: string | null
  created_at: string
  logged_in: boolean
  has_state: boolean
}

export interface LoginStatus {
  pending: boolean
  logged_in?: boolean
  detail?: string
  cookies?: number
}

export interface ImportResult {
  imported: number
  logged_in: boolean
  detail?: string
}

export interface Health {
  ok: boolean
  version: string
  time: string
  pid?: number
  restarting?: boolean
  data_dir: string
  headless: boolean
  browser: string
  contact?: boolean
  chat_monitor?: boolean
  chat_unseen?: number
  prompt_version?: string
}

export interface LogEvent {
  ts: string
  level: 'info' | 'ok' | 'warn' | 'error' | 'score' | string
  msg: string
  watch?: string
  run?: number
  score?: number
  account?: string
  items_changed?: boolean
}

export type SettingsPayload = Record<string, string>

// --------------------------------------------------------------------------- 接口

export function getHealth(signal?: AbortSignal): Promise<Health> {
  return get<Health>('/health', signal)
}

function withTimeout<T>(run: (signal: AbortSignal) => Promise<T>, ms: number): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), ms)
  return run(controller.signal).finally(() => window.clearTimeout(timer))
}

export function restartService(): Promise<{ ok: boolean; restarting: boolean }> {
  return withTimeout(
    (signal) => request<{ ok: boolean; restarting: boolean }>('/system/restart', { method: 'POST', signal }),
    5000,
  )
}

export async function waitUntilHealthy(timeoutMs = 60000): Promise<boolean> {
  const started = Date.now()
  while (Date.now() - started < timeoutMs) {
    await new Promise((resolve) => window.setTimeout(resolve, 400))
    try {
      // 单次探测必须有超时：端口被幽灵监听占住时 TCP 能连上却永远不回包，
      // 不带超时的 fetch 会一直挂着，页面就永远停在“正在重启…”。
      const health = await withTimeout((signal) => getHealth(signal), 1500)
      if (health.ok && !health.restarting) return true
    } catch {
      // 进程还没起来，或这一次探测超时
    }
  }
  return false
}

export function getOverview(signal?: AbortSignal): Promise<Overview> {
  return get<Overview>('/overview', signal)
}

export function getWatches(signal?: AbortSignal): Promise<Watch[]> {
  return get<Watch[]>('/watches', signal)
}

export function createWatch(payload: WatchInput): Promise<Watch> {
  return send<Watch>('/watches', 'POST', payload)
}

export function patchWatch(id: number, payload: Partial<WatchInput> & { enabled?: boolean }): Promise<Watch> {
  return send<Watch>(`/watches/${id}`, 'PATCH', payload)
}

export function deleteWatch(id: number): Promise<void> {
  return send<void>(`/watches/${id}`, 'DELETE')
}

export function getWatchItemsSummary(
  id: number,
): Promise<{ items: number; exclusive: number; shared: number }> {
  return get<{ items: number; exclusive: number; shared: number }>(`/watches/${id}/items/summary`)
}

export function clearWatchItems(
  id: number,
): Promise<{ deleted_items: number; deleted_links: number; kept_shared: number }> {
  return send<{ deleted_items: number; deleted_links: number; kept_shared: number }>(
    `/watches/${id}/items`,
    'DELETE',
  )
}

export function runWatch(id: number): Promise<{ started: boolean }> {
  return send<{ started: boolean }>(`/watches/${id}/run`, 'POST')
}

export function previewWatch(payload: WatchInput): Promise<PreviewResult> {
  return send<PreviewResult>('/preview', 'POST', payload)
}

export function generateWatchCriteria(payload: {
  name: string
  keyword: string
  note: string
}): Promise<{ criteria: string }> {
  return send<{ criteria: string }>('/watches/generate-criteria', 'POST', payload)
}

export interface ItemsQuery {
  watch_id?: number | null
  min_score?: number
  search?: string
  limit?: number
  offset?: number
  order?: 'score' | 'new' | 'publish' | 'price' | 'discount' | 'ai'
  feedback?: string
  include_gone?: boolean
  ai?: '' | 'none' | 'stale' | 'done'
}

export function getItems(
  params: ItemsQuery = {},
  signal?: AbortSignal,
): Promise<{ items: ItemRow[]; total: number; hidden: number }> {
  return get<{ items: ItemRow[]; total: number; hidden: number }>(
    `/items${query({
      watch_id: params.watch_id,
      min_score: params.min_score,
      search: params.search,
      limit: params.limit,
      offset: params.offset,
      order: params.order,
      feedback: params.feedback,
      include_gone: params.include_gone ? 1 : undefined,
      ai: params.ai,
    })}`,
    signal,
  )
}

export function reviewItems(
  itemIds: string[],
  limit = 8,
): Promise<{ started: boolean; queued: number; reason?: string }> {
  return send<{ started: boolean; queued: number; reason?: string }>('/items/review', 'POST', {
    item_ids: itemIds,
    limit,
  })
}

export function recheckItems(): Promise<{ started: boolean; queued: number; remaining: number }> {
  return send<{ started: boolean; queued: number; remaining: number }>('/items/recheck', 'POST')
}

export function setItemSold(itemId: string, sold: boolean, reason = ''): Promise<{ ok: boolean; sold: boolean }> {
  return send<{ ok: boolean; sold: boolean }>(`/items/${encodeURIComponent(itemId)}/status`, 'POST', {
    sold,
    reason,
  })
}

export function getItem(itemId: string, watchId?: number, signal?: AbortSignal): Promise<ItemDetailPayload> {
  return get<ItemDetailPayload>(`/items/${encodeURIComponent(itemId)}${query({ watch_id: watchId })}`, signal)
}

export function setFeedback(itemId: string, feedback: FeedbackValue, note = ''): Promise<{ ok: boolean }> {
  return send<{ ok: boolean }>(`/items/${encodeURIComponent(itemId)}/feedback`, 'POST', { feedback, note })
}

export function adjudicateItem(itemId: string, watchId?: number): Promise<{ llm: LlmResult; watch_id: number }> {
  return send<{ llm: LlmResult; watch_id: number }>(
    `/items/${encodeURIComponent(itemId)}/adjudicate${query({ watch_id: watchId })}`,
    'POST',
  )
}

export function followupItem(
  itemId: string,
  text: string,
  watchId?: number,
): Promise<{ llm: LlmResult; watch_id: number; followups: Followup[] }> {
  return send<{ llm: LlmResult; watch_id: number; followups: Followup[] }>(
    `/items/${encodeURIComponent(itemId)}/followup`,
    'POST',
    { text, watch_id: watchId ?? null },
  )
}

export function contactItem(
  itemId: string,
  text: string,
  requestId: string,
  watchId?: number,
): Promise<ContactResult> {
  return send<ContactResult>(`/items/${encodeURIComponent(itemId)}/contact`, 'POST', {
    text,
    request_id: requestId,
    watch_id: watchId ?? null,
  })
}

export function getChatConversations(signal?: AbortSignal): Promise<ChatConversationsResult> {
  return get<ChatConversationsResult>('/chat/conversations', signal)
}

export function getChatMessages(itemId: string, signal?: AbortSignal): Promise<ChatMessagesResult> {
  return get<ChatMessagesResult>(`/chat/messages${query({ item_id: itemId })}`, signal)
}

export function markChatRead(itemId = ''): Promise<{ ok: boolean; unseen: number }> {
  return send<{ ok: boolean; unseen: number }>('/chat/mark-read', 'POST', { item_id: itemId })
}

export function suggestChatReply(itemId: string): Promise<ChatSuggestResult> {
  return send<ChatSuggestResult>('/chat/suggest', 'POST', { item_id: itemId })
}

export function sendChatReply(
  itemId: string,
  text: string,
  suggestionId: number | null,
  requestId: string,
  watchId?: number,
): Promise<ContactResult> {
  return send<ContactResult>('/chat/reply', 'POST', {
    item_id: itemId,
    text,
    suggestion_id: suggestionId,
    request_id: requestId,
    watch_id: watchId ?? null,
  })
}

export function runChatMonitor(): Promise<Record<string, unknown>> {
  return send<Record<string, unknown>>('/chat/monitor/run', 'POST')
}

export function previewAutoSend(limit = 5): Promise<{ items: AutoSendPreviewItem[]; count: number }> {
  return send<{ items: AutoSendPreviewItem[]; count: number }>(
    `/chat/auto-send/preview${query({ limit })}`,
    'POST',
  )
}

export function runAutoSend(): Promise<Record<string, unknown>> {
  return send<Record<string, unknown>>('/chat/auto-send/run', 'POST')
}

export function getRuns(limit = 30, signal?: AbortSignal): Promise<RunRow[]> {
  return get<RunRow[]>(`/runs${query({ limit })}`, signal)
}

export function getAccounts(signal?: AbortSignal): Promise<Account[]> {
  return get<Account[]>('/accounts', signal)
}

export function startLogin(name: string): Promise<{ started: boolean; reason?: string }> {
  return send<{ started: boolean; reason?: string }>(`/accounts/${encodeURIComponent(name)}/login`, 'POST')
}

export function getLoginStatus(name: string): Promise<LoginStatus> {
  return get<LoginStatus>(`/accounts/${encodeURIComponent(name)}/status`)
}

export function importLogin(name: string, path: string): Promise<ImportResult> {
  return send<ImportResult>(`/accounts/${encodeURIComponent(name)}/import`, 'POST', { path })
}

export type SettingsResult = SettingsPayload & {
  has_llm_key?: boolean
  has_telegram_token?: boolean
  has_search_key?: boolean
}

export function getSettings(signal?: AbortSignal): Promise<SettingsResult> {
  return get<SettingsResult>('/settings', signal)
}

export function putSettings(values: Record<string, string>): Promise<{ ok: boolean }> {
  return send<{ ok: boolean }>('/settings', 'PUT', { values })
}

export function testNotify(): Promise<{ ok: boolean; results: Record<string, boolean> }> {
  return send<{ ok: boolean; results: Record<string, boolean> }>('/notify/test', 'POST')
}

export function getLogs(limit = 200): Promise<LogEvent[]> {
  return get<LogEvent[]>(`/logs${query({ limit })}`)
}

export const EVENTS_URL = '/api/events'
