import { describe, expect, it, vi } from 'vitest'
import { HttpApi } from './http'
import { ApiError } from './error'
import { apiMessage } from './message'
import { isContactRevealed, normalizeIntentContact } from './contact'
import {
  abstractTooShort,
  achievementBody,
  changes,
  demandBody,
  editable,
  importedFields,
  missingDoiAbstract,
  pdfError,
  validateEditor,
  submitEdit,
} from '../utils/publication'
import { fixtures } from '../mock/api'
import { usePipelineRun } from '../composables/usePipelineRun'

function client(data: unknown = null, status = 200) {
  const fetch = vi.fn<typeof globalThis.fetch>(async () =>
    Response.json(
      { code: status >= 400 ? status * 100 + 1 : 0, message: 'test', data },
      { status },
    ),
  )
  const api = new HttpApi({ fetch, getToken: () => 'session' })
  function request(i = 0) {
    const [url, options] = fetch.mock.calls[i]
    return {
      url,
      method: options?.method,
      headers: new Headers(options?.headers),
      body: options?.body,
    }
  }
  return { api, request, fetch }
}

describe('v0.3.0 account and publication', () => {
  it('turns encrypted, scanned, and corrupt PDF 422 details into usable guidance', () => {
    for (const detail of [
      'Encrypted PDF; try DOI import or manual entry',
      'PDF has insufficient extractable text (possibly scanned); try DOI import or manual entry',
      'Unreadable or corrupt PDF; try DOI import or manual entry',
    ]) {
      expect(apiMessage(new ApiError(42201, detail, 422))).toContain('改用 DOI 导入或手动填写')
    }
    expect(apiMessage(new ApiError(42201, 'Validation error', 422))).toBe('请检查填写内容和格式。')
  })

  it('registers without JWT, but authenticates PATCH and preserves a cleared contact', async () => {
    const { api, request } = client()
    await api.register({
      username: 'researcher1',
      password: 'test-only',
      role: 'researcher',
      organization: 'test',
      display_name: 'tester',
      contact_email: null,
      contact_phone: '123456',
    })
    expect(request().headers.has('Authorization')).toBe(false)
    expect(request().url).toBe('/api/v1/auth/register')
    await api.updateProfile({ contact_email: null })
    expect(request(1)).toMatchObject({
      method: 'PATCH',
      url: '/api/v1/auth/profile',
      body: '{"contact_email":null}',
    })
    expect(request(1).headers.get('Authorization')).toBe('Bearer session')
  })
  it('sends PDF as file, letting the browser set the multipart boundary', async () => {
    const { api, request } = client()
    const file = new File(['pdf'], 'a.PDF', { type: 'application/pdf' })
    expect(pdfError(file)).toBe('')
    await api.importPdf(file)
    const { url, body, headers } = request()
    expect(url).toBe('/api/v1/achievements/import/pdf')
    expect(headers.has('Content-Type')).toBe(false)
    expect((body as FormData).get('file')).toBe(file)
    expect(pdfError(new File(['x'], 'a.txt', { type: 'application/pdf' }))).not.toBe('')
    expect(pdfError(new File(['x'], 'a.pdf', { type: 'text/plain' }))).not.toBe('')
    const boundary = new File([new Uint8Array(10 * 1024 * 1024)], 'a.pdf', {
      type: 'application/pdf',
    })
    expect(pdfError(boundary)).toBe('')
    expect(pdfError(new File([boundary, 'x'], 'a.pdf', { type: 'application/pdf' }))).toContain(
      '10 MB',
    )
  })
  it('maps suggested fields without sending back raw paper text or review metadata', () => {
    const input = importedFields({
      source: 'user_pdf',
      type: 'article',
      title_original: 'T',
      abstract_original: 'a'.repeat(30),
      suggested_tech_field: 'electrolyte',
      suggested_metrics: [],
      suggested_trl: 4,
      raw_excerpt: 'not for publication',
    })
    expect(input).toMatchObject({ primary_tech_field: 'electrolyte', trl: 4, source: 'user_pdf' })
    expect(input).not.toHaveProperty('raw_excerpt')
    const form = editable(fixtures.achievements[0])
    form.doi = '  '
    expect(achievementBody(form).doi).toBeUndefined()
    form.description = '短'.repeat(29)
    expect(validateEditor(form, true)).toContain('30')
    form.description += '字'
    expect(validateEditor(form, true)).toBe('')
    expect(achievementBody(form)).not.toHaveProperty('publisher_user_id')
    expect(achievementBody(form)).not.toHaveProperty('review_status')
  })
  it('skips PUT for unchanged achievements and demands', async () => {
    const { api, fetch } = client()
    for (const record of [fixtures.achievements[0], fixtures.demands[0]]) {
      const form = editable(record)
      form.title += ' '
      expect(await submitEdit(api, record, form)).toContain('未检测到修改')
    }
    expect(fetch).not.toHaveBeenCalled()
  })
  it('blocks clearing stored fields even alongside valid edits', async () => {
    const { api, fetch } = client()
    const a = { ...fixtures.achievements[0], trl: 4, doi: '10.1234/example' }
    const d = { ...fixtures.demands[0], budget_range: '面议', timeline: '3 周' }
    expect(await submitEdit(api, a, { ...editable(a), title: '新标题', trl: null })).toContain(
      'TRL',
    )
    expect(await submitEdit(api, a, { ...editable(a), doi: '  ' })).toContain('DOI')
    expect(await submitEdit(api, d, { ...editable(d), budget: '' })).toContain('预算范围')
    expect(await submitEdit(api, d, { ...editable(d), timeline: ' ' })).toContain('项目周期')
    expect(fetch).not.toHaveBeenCalled()
  })
  it('offers immediate retry and polls the original run only after redispatch', async () => {
    const fetcher = vi.fn(),
      retryer = vi.fn()
    const tracker = usePipelineRun({ fetcher, retryer })
    tracker.start('run-1', true)
    expect(tracker.canRetry.value).toBe(true)
    expect(tracker.message.value).toContain('待重试')
    expect(fetcher).not.toHaveBeenCalled()
    fetcher.mockResolvedValue({ status: 'success' })
    await tracker.retry()
    expect(retryer).toHaveBeenCalledWith('run-1')
    expect(fetcher).toHaveBeenCalledWith('run-1')
    expect(tracker.canRetry.value).toBe(false)
    tracker.stop()
  })
  it('uses patch-like PUT and accepts no recomputation for timeline-only edits', async () => {
    const { api, request } = client({ demand_id: 'd/1', run_id: null })
    const record = { ...fixtures.demands[0], demand_id: 'd/1', timeline: '1 周' }
    const form = editable(record)
    const before = demandBody(form)
    expect(changes(before, demandBody(form))).toEqual({})
    form.timeline = '2 周'
    const result = await submitEdit(api, record, form)
    if (typeof result === 'string') throw new Error(result)
    expect(request()).toMatchObject({
      url: '/api/v1/demands/d%2F1',
      method: 'PUT',
      body: JSON.stringify({ timeline: '2 周' }),
    })
    expect(result.data.run_id).toBeNull()
  })
  it('separates legacy inequality operators on edit without inventing a change', () => {
    const record = {
      ...fixtures.demands[0],
      technical_metrics: [{ name: '容量', value: '>=10', unit: 'Ah' }],
    }
    const form = editable(record)
    expect(form.metrics[0]).toMatchObject({ operator: '>=', value: '10' })
    expect(changes(demandBody(form), demandBody(editable(record)))).toEqual({})
  })
  it('retains the DOI source and whitelists draft fields', () => {
    const draft = {
      source: 'openalex' as const,
      source_id: 'W1',
      doi: '10.1234/example',
      title_original: 'Example',
      abstract_original: 'abc',
      authors: ['redacted'],
      source_url: 'https://example.org',
    }
    const body = importedFields(draft)
    expect(body).toMatchObject({ source_id: 'W1', doi: draft.doi, type: 'article' })
    expect(body).not.toHaveProperty('authors')
  })
  it('TC-11: keeps a DOI draft without an abstract and requires 30 characters before creation', async () => {
    const doi = '10.48550/arXiv.1606.00546'
    const { api, fetch } = client({
      source: 'openalex',
      source_id: 'W2408679248',
      doi,
      title_original: 'Wind forecasting',
      abstract_original: '',
    })
    const { data } = await api.importDoi(doi)
    expect(missingDoiAbstract(data)).toBe(true)
    expect(missingDoiAbstract({ ...data, abstract_original: 'Existing abstract' })).toBe(false)
    const draft = importedFields(data)
    expect(draft).toMatchObject({
      source: 'openalex',
      source_id: 'W2408679248',
      doi,
      abstract_original: '',
    })
    const form = {
      ...editable(),
      title: draft.title_original,
      field: 'wind',
      description: draft.abstract_original,
    }
    expect(abstractTooShort(form.description)).toBe(true)
    expect(validateEditor(form, true)).not.toBe('')
    form.description = ` ${'风'.repeat(29)} `
    expect(abstractTooShort(form.description)).toBe(true)
    expect(validateEditor(form, true)).toContain('30')
    form.description = form.description.trim() + '电'
    expect(abstractTooShort(form.description)).toBe(false)
    expect(validateEditor(form, true)).toBe('')
    expect(fetch).toHaveBeenCalledTimes(1)
  })
  it('does not convert a valid but unimplemented import into a draft', async () => {
    await expect(client(null, 503).api.importDoi('10.1234/example')).rejects.toMatchObject({
      code: 50301,
    })
  })
  it('distinguishes zero from missing progress and clears it on a new run', async () => {
    const tracker = usePipelineRun({
      fetcher: async (id) => ({
        run_id: id,
        stage: 'match',
        status: 'success',
        started_at: null,
        finished_at: null,
        progress: id === 'a' ? 0 : null,
      }),
    })
    tracker.start('a')
    await Promise.resolve()
    expect(tracker.runInfo.value?.progress).toBe(0)
    tracker.start('b')
    expect(tracker.runInfo.value).toBeUndefined()
    await Promise.resolve()
    expect(tracker.runInfo.value?.progress).toBeNull()
    tracker.stop()
  })
})
describe('v0.3.0 discovery and permissions', () => {
  it('passes ranking from the list through the detail and export', async () => {
    const { api, request } = client()
    await api.getMatches('research', 'a', { ranking: 'reranker', min_score: 80 })
    await api.getMatch('m', 'reranker')
    await api.exportMatch('m', 'reranker')
    expect(request().url).toBe('/api/v1/achievements/a/matches?ranking=reranker&min_score=80')
    expect(request(1).url).toBe('/api/v1/matches/m?ranking=reranker')
    expect(request(2).url).toBe('/api/v1/matches/m/export?format=markdown&ranking=reranker')
  })
  it('combines public pool filters on the server', async () => {
    const { api, request } = client()
    await api.getDemands({
      publication_status: 'published',
      trl_min: 2,
      trl_max: 5,
      cooperation_mode: 'license',
      keyword: '电池',
    })
    expect(
      Object.fromEntries(new URL(String(request().url), 'https://test.invalid').searchParams),
    ).toEqual({
      publication_status: 'published',
      trl_min: '2',
      trl_max: '5',
      cooperation_mode: 'license',
      keyword: '电池',
    })
  })
  it('supports no prior feedback and never adds a user id to submitted feedback', async () => {
    const { api, request } = client()
    expect((await api.getFeedback('m')).data).toBeNull()
    const feedback = { rating: 'irrelevant' as const, reason_tags: [], comment: null }
    await api.saveFeedback('m', feedback)
    expect(request(1)).toMatchObject({
      method: 'POST',
      url: '/api/v1/matches/m/feedback',
      body: JSON.stringify(feedback),
    })
  })
  it('keeps mixed contact flags and does not reveal a closed intent', () => {
    const contact = normalizeIntentContact({
      intent_id: 'i',
      status: 'confirmed',
      is_simulated: false,
      researcher_contact: { name: 'A', phone: null, organization: 'Lab', is_simulated: false },
      enterprise_contact: { name: 'B', is_simulated: true },
    })
    expect(contact.is_simulated).toBe(false)
    expect(contact.contacts.map((c) => c.is_simulated)).toEqual([false, true])
    expect(contact.contacts[0].organization).toBe('Lab')
    expect(isContactRevealed({ status: 'closed', contact_revealed: true })).toBe(false)
  })
  it('sends note, close and received count to distinct intent routes', async () => {
    const { api, request } = client()
    await api.createIntent({ achievement_id: 'a', demand_id: 'd', note: '一起交流' })
    await api.closeIntent('i')
    await api.unreadCount()
    expect(request().body).toContain('一起交流')
    expect(request(1)).toMatchObject({ url: '/api/v1/intents/i/close', method: 'POST' })
    expect(request(2).url).toBe('/api/v1/intents/unread-count')
  })
  it('uses separate retry APIs and reads the new run id on HTTP 202', async () => {
    const { api, request } = client(
      { original_run_id: 'r', new_run_id: 'r2', dispatch_status: 'submitted' },
      202,
    )
    await api.retryPipelineRun('r')
    const result = await api.adminRetry('r')
    expect(request().url).toBe('/api/v1/pipeline-runs/r/retry')
    expect(request(1).url).toBe('/api/v1/admin/pipeline-runs/r/retry')
    expect(result.data.new_run_id).toBe('r2')
  })
})
