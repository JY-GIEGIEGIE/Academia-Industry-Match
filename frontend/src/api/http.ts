import { normalizeIntentContact } from './contact'
import { ApiError } from './error'
import { getAccessToken } from './session'
import type {
  Registration,
  Profile,
  ProfileFields,
  DoiDraft,
  PdfDraft,
  AchievementInput,
  DemandInput,
  Feedback,
  FeedbackInput,
  Ranking,
  ReviewStatus,
  ReviewInput,
  ReviewItem,
  AdminRun,
  Achievement,
  AchievementSummary,
  ApiResponse,
  CreateIntentRequest,
  Demand,
  DemandSummary,
  Intent,
  IntentContactResponse,
  IntentUpdateResult,
  LoginData,
  Match,
  MatchSummary,
  Page,
  Perspective,
  PipelineRetryResult,
  PipelineRun,
  PublishAchievementRequest,
  PublishAchievementResult,
  PublishDemandRequest,
  PublishDemandResult,
  Taxonomy,
  User,
} from '../types'
import type {
  AchievementListParams,
  ApiClient,
  DemandListParams,
  IntentListParams,
  MatchListParams,
} from './types'

interface HttpOptions {
  baseUrl?: string
  fetch?: typeof fetch
  getToken?: () => string | null
}

function isApiResponse(value: unknown): value is ApiResponse<unknown> {
  return (
    typeof value === 'object' &&
    value !== null &&
    'code' in value &&
    typeof value.code === 'number' &&
    'message' in value &&
    typeof value.message === 'string' &&
    'data' in value
  )
}

export class HttpApi implements ApiClient {
  private readonly baseUrl: string
  private readonly fetcher: typeof fetch
  private readonly getToken: () => string | null
  private unauthorized?: (requestToken: string | null) => void

  constructor(options: HttpOptions = {}) {
    this.baseUrl = (options.baseUrl || '/api/v1').replace(/\/+$/, '')
    this.fetcher = options.fetch ?? ((...args) => globalThis.fetch(...args))
    this.getToken = options.getToken ?? getAccessToken
  }

  onUnauthorized(callback: (requestToken: string | null) => void) {
    this.unauthorized = callback
  }

  private async request<T>(
    path: string,
    options: {
      query?: object
      body?: object
      method?: 'POST' | 'PATCH' | 'PUT'
      anonymous?: boolean
    } = {},
  ) {
    const query = new URLSearchParams()
    for (const [key, value] of Object.entries(options.query ?? {})) {
      if (value !== undefined && value !== null) query.set(key, String(value))
    }
    const search = query.toString()
    const headers = new Headers({ Accept: 'application/json' })
    const token = options.anonymous ? null : this.getToken()
    if (token) headers.set('Authorization', `Bearer ${token}`)
    const body =
      options.body instanceof FormData ? options.body : options.body && JSON.stringify(options.body)
    if (typeof body === 'string') headers.set('Content-Type', 'application/json')

    let response: Response
    try {
      response = await this.fetcher(this.baseUrl + path + (search ? `?${search}` : ''), {
        method: options.method ?? 'GET',
        headers,
        body,
      })
    } catch {
      throw new ApiError(50301, '无法连接 API 服务')
    }

    if (response.status === 401) this.unauthorized?.(token)
    const payload: unknown = await response.json().catch(() => null)
    if (!response.ok) {
      if (isApiResponse(payload) && payload.code !== 0) {
        throw new ApiError(payload.code, payload.message, response.status)
      }
      throw new ApiError(
        response.status * 100 + 1,
        `API 请求失败（HTTP ${response.status}）`,
        response.status,
      )
    }
    if (!isApiResponse(payload)) {
      throw new ApiError(50001, 'API 响应格式无效', response.status)
    }
    if (payload.code !== 0) throw new ApiError(payload.code, payload.message, response.status)
    return payload as ApiResponse<T>
  }

  login(username: string, password: string) {
    return this.request<LoginData>('/auth/login', {
      method: 'POST',
      body: { username, password },
      anonymous: true,
    })
  }

  register(body: Registration) {
    return this.request<LoginData>('/auth/register', { method: 'POST', anonymous: true, body })
  }
  profile() {
    return this.request<Profile>('/auth/profile')
  }
  updateProfile(body: Partial<ProfileFields>) {
    return this.request<Profile>('/auth/profile', { method: 'PATCH', body })
  }
  changePassword(current_password: string, new_password: string) {
    return this.request<unknown>('/auth/password', {
      method: 'POST',
      body: { current_password, new_password },
    })
  }
  importDoi(doi: string) {
    return this.request<DoiDraft>('/achievements/import/doi', { method: 'POST', body: { doi } })
  }
  importPdf(file: File) {
    const body = new FormData()
    body.append('file', file)
    return this.request<PdfDraft>('/achievements/import/pdf', { method: 'POST', body })
  }
  createAchievement(body: AchievementInput) {
    return this.request<PublishAchievementResult>('/achievements/create', { method: 'POST', body })
  }
  createDemand(body: DemandInput) {
    return this.request<PublishDemandResult>('/demands/create', { method: 'POST', body })
  }
  updateAchievement(id: string, body: Partial<AchievementInput>) {
    return this.request<{ achievement_id: string; run_id: string | null }>(
      `/achievements/${encodeURIComponent(id)}`,
      { method: 'PUT', body },
    )
  }
  updateDemand(id: string, body: Partial<DemandInput>) {
    return this.request<{ demand_id: string; run_id: string | null }>(
      `/demands/${encodeURIComponent(id)}`,
      { method: 'PUT', body },
    )
  }
  getFeedback(id: string) {
    return this.request<Feedback | null>(`/matches/${encodeURIComponent(id)}/feedback`)
  }
  saveFeedback(id: string, body: FeedbackInput) {
    return this.request<Feedback>(`/matches/${encodeURIComponent(id)}/feedback`, {
      method: 'POST',
      body,
    })
  }
  myFeedback(page: number) {
    return this.request<Page<Feedback>>('/feedback/mine', { query: { page, page_size: 10 } })
  }
  exportMatch(id: string, ranking: Ranking) {
    return this.request<{ filename: string; content_type: string; markdown: string }>(
      `/matches/${encodeURIComponent(id)}/export`,
      { query: { format: 'markdown', ranking } },
    )
  }
  unreadCount() {
    return this.request<{ pending_confirm_count: number }>('/intents/unread-count')
  }
  closeIntent(id: string) {
    return this.request<IntentUpdateResult>(`/intents/${encodeURIComponent(id)}/close`, {
      method: 'POST',
    })
  }
  overview() {
    return this.request<Record<string, unknown>>('/admin/overview')
  }
  rerankerStatus() {
    return this.request<Record<string, unknown>>('/admin/reranker/status')
  }
  reviewQueue(review_status: ReviewStatus, page: number) {
    return this.request<Page<ReviewItem>>('/admin/review-queue', {
      query: { review_status, page, page_size: 20 },
    })
  }
  review(id: string, body: ReviewInput) {
    return this.request<{ run_id?: string | null }>(
      `/admin/achievements/${encodeURIComponent(id)}/review`,
      { method: 'POST', body },
    )
  }
  adminRuns(status: 'failed' | 'partial' | 'running', page: number) {
    return this.request<Page<AdminRun>>('/admin/pipeline-runs', {
      query: { status, page, page_size: 20 },
    })
  }
  adminRetry(id: string) {
    return this.request<{ new_run_id: string; original_run_id: string; dispatch_status: string }>(
      `/admin/pipeline-runs/${encodeURIComponent(id)}/retry`,
      { method: 'POST' },
    )
  }

  me() {
    return this.request<User>('/auth/me')
  }

  getAchievements(query?: AchievementListParams) {
    return this.request<Page<AchievementSummary>>('/achievements', { query })
  }

  getAchievement(id: string) {
    return this.request<Achievement>(`/achievements/${encodeURIComponent(id)}`)
  }

  publishAchievement(body: PublishAchievementRequest) {
    return this.request<PublishAchievementResult>('/achievements', { method: 'POST', body })
  }

  getDemands(query?: DemandListParams) {
    return this.request<Page<DemandSummary>>('/demands', { query })
  }

  getDemand(id: string) {
    return this.request<Demand>(`/demands/${encodeURIComponent(id)}`)
  }

  publishDemand(body: PublishDemandRequest) {
    return this.request<PublishDemandResult>('/demands', { method: 'POST', body })
  }

  getTaxonomy() {
    return this.request<Taxonomy>('/taxonomy')
  }

  getPipelineRun(id: string) {
    return this.request<PipelineRun>(`/pipeline-runs/${encodeURIComponent(id)}`)
  }

  retryPipelineRun(id: string) {
    return this.request<PipelineRetryResult>(`/pipeline-runs/${encodeURIComponent(id)}/retry`, {
      method: 'POST',
    })
  }

  getMatches(view: Perspective, id: string, query?: MatchListParams) {
    const side = view === 'enterprise' ? 'demands' : 'achievements'
    return this.request<Page<MatchSummary>>(`/${side}/${encodeURIComponent(id)}/matches`, { query })
  }

  getMatch(id: string, ranking?: Ranking) {
    return this.request<Match>(`/matches/${encodeURIComponent(id)}`, { query: { ranking } })
  }

  createIntent(body: CreateIntentRequest) {
    return this.request<Intent>('/intents', { method: 'POST', body })
  }

  listIntents(query?: IntentListParams) {
    return this.request<Page<Intent>>('/intents', { query })
  }

  confirmIntent(id: string) {
    return this.request<IntentUpdateResult>(`/intents/${encodeURIComponent(id)}/confirm`, {
      method: 'POST',
    })
  }

  declineIntent(id: string) {
    return this.request<IntentUpdateResult>(`/intents/${encodeURIComponent(id)}/decline`, {
      method: 'POST',
    })
  }

  async getIntentContact(id: string) {
    const response = await this.request<IntentContactResponse>(
      `/intents/${encodeURIComponent(id)}/contact`,
    )
    return { ...response, data: normalizeIntentContact(response.data) }
  }
}
