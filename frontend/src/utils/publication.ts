import type { HttpApi } from '../api/http'
import type {
  Achievement,
  AchievementInput,
  Demand,
  DemandInput,
  DoiDraft,
  PdfDraft,
  Metric,
} from '../types'

export function pdfError(file: File) {
  if (!/\.pdf$/i.test(file.name) || file.type !== 'application/pdf') return '请选择 PDF 文件。'
  if (!file.size) return '文件为空，请重新选择。'
  if (file.size > 10 * 1024 * 1024) return 'PDF 不能超过 10 MB。'
  return ''
}

export function importedFields(draft: DoiDraft | PdfDraft): AchievementInput {
  const base = {
    title_original: draft.title_original,
    abstract_original: draft.abstract_original,
    type: draft.type || 'article',
  }
  if (draft.source === 'user_pdf')
    return {
      ...base,
      source: draft.source,
      primary_tech_field: draft.suggested_tech_field ?? '',
      trl: draft.suggested_trl,
      key_metrics: draft.suggested_metrics ?? [],
    }
  return {
    ...base,
    source: 'openalex',
    source_id: draft.source_id,
    doi: draft.doi,
    source_url: draft.source_url,
    publication_year: draft.publication_year ?? undefined,
    language: draft.language,
    primary_tech_field: '',
  }
}

// Keep server-owned metadata out of PUT and don't send unmodified arrays back to the worker.
export function changes<T extends object>(before: T, after: T): Partial<T> {
  const patch: Partial<T> = {}
  for (const key of Object.keys(after) as (keyof T)[]) {
    if (JSON.stringify(before[key]) !== JSON.stringify(after[key])) patch[key] = after[key]
  }
  return patch
}

export async function submitEdit(
  api: Pick<HttpApi, 'updateAchievement' | 'updateDemand'>,
  record: Achievement | Demand,
  form: EditorFields,
) {
  const initial = editable(record)
  const protectedFields = {
    trl: '技术成熟度（TRL）',
    doi: 'DOI',
    year: '发表年份',
    budget: '预算范围',
    timeline: '项目周期',
    until: '有效期',
  } as const
  const cleared = (Object.keys(protectedFields) as (keyof typeof protectedFields)[])
    .filter((key) => String(initial[key] ?? '').trim() && !String(form[key] ?? '').trim())
    .map((key) => protectedFields[key])
  if (cleared.length) return `已填写的${cleared.join('、')}不能清空，请修改后再保存。`
  const unchanged = '未检测到修改，未提交。'
  if ('achievement_id' in record) {
    const patch = changes(achievementBody(initial), achievementBody(form))
    if (!Object.keys(patch).length) return unchanged
    return api.updateAchievement(record.achievement_id, patch)
  }
  const patch = changes(demandBody(initial), demandBody(form))
  if (!Object.keys(patch).length) return unchanged
  return api.updateDemand(record.demand_id, patch)
}

// Older demands encode the comparison inside the value rather than a separate operator.
function demandMetric(metric: Metric): Metric {
  if (metric.operator) return { ...metric }
  const match = String(metric.value).match(/^(>=|<=|=|>|<|≥|≤)\s*(.+)$/)
  if (!match) return { ...metric }
  return { ...metric, operator: match[1].replace('≥', '>=').replace('≤', '<='), value: match[2] }
}
export function editable(record?: Achievement | Demand) {
  const a = record && 'achievement_id' in record ? record : undefined
  const d = record && 'demand_id' in record ? record : undefined
  return {
    title: a?.title_original ?? d?.title ?? '',
    description: a?.abstract_original ?? d?.pain_point ?? '',
    solution: d?.expected_solution ?? '',
    field: a?.tech_fields.find((t) => t.is_primary)?.code ?? d?.tech_fields[0] ?? '',
    trl: a?.trl ?? d?.required_trl ?? null,
    modes: [...(record?.cooperation_modes ?? [])],
    scenarios: [...(record?.application_scenarios ?? [])],
    metrics: d
      ? d.technical_metrics.map(demandMetric)
      : (a?.key_metrics ?? []).map((m) => ({ ...m })),
    budget: d?.budget_range ?? '',
    timeline: d?.timeline ?? '',
    region: d?.region ?? '',
    until: d?.valid_until ?? '',
    url: a?.source_url ?? '',
    year: a?.publication_year,
    doi: a?.doi ?? '',
    type: a?.type ?? '',
    language: a?.language ?? '',
  }
}
export type EditorFields = ReturnType<typeof editable>
export function missingDoiAbstract(draft: DoiDraft | PdfDraft) {
  return draft.source === 'openalex' && !draft.abstract_original.trim()
}

export function abstractTooShort(text: string) {
  return Array.from(text.trim()).length < 30
}

export function validateEditor(form: EditorFields, research: boolean) {
  if (!form.title.trim() || !form.description.trim() || !form.field)
    return '请填写标题、技术领域和正文。'
  if (research && abstractTooShort(form.description)) return '摘要至少需要 30 个字。'
  if (!research && (!form.solution.trim() || !form.trl))
    return '请填写期望方案，选择要求的技术成熟度。'
  if (form.metrics.some((m) => !m.name?.trim() || !String(m.value ?? '').trim()))
    return '请补全技术指标名称和值，或删除空白指标。'
  return ''
}
function common(form: EditorFields) {
  return {
    primary_tech_field: form.field,
    application_scenarios: form.scenarios,
    cooperation_modes: form.modes,
  }
}
export function achievementBody(f: EditorFields): AchievementInput {
  return {
    ...common(f),
    title_original: f.title.trim(),
    abstract_original: f.description.trim(),
    trl: f.trl ?? null,
    key_metrics: f.metrics,
    source_url: f.url.trim(),
    doi: f.doi.trim() || undefined,
    publication_year: f.year ?? undefined,
    type: f.type || undefined,
    language: f.language || undefined,
  }
}
export function demandBody(f: EditorFields): DemandInput {
  return {
    ...common(f),
    title: f.title.trim(),
    pain_point: f.description.trim(),
    expected_solution: f.solution.trim(),
    required_trl: f.trl!,
    technical_metrics: f.metrics.map(({ name, operator, value, unit }: Metric) => ({
      name,
      operator: operator || '=',
      value,
      unit: unit ?? '',
    })),
    budget_range: f.budget.trim() || null,
    timeline: f.timeline.trim() || null,
    region: f.region || undefined,
    valid_until: f.until || undefined,
  }
}
