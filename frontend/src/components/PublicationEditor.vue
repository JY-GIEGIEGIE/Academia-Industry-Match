<script setup lang="ts">
import { ref } from 'vue'
import { productApi, ApiError } from '../api'
import { apiMessage } from '../api/message'
import type { Achievement, Demand, Taxonomy, AchievementInput } from '../types'
import {
  abstractTooShort,
  achievementBody,
  submitEdit,
  demandBody,
  editable,
  importedFields,
  missingDoiAbstract,
  pdfError,
  validateEditor,
} from '../utils/publication'

const props = defineProps<{
  record?: Achievement | Demand
  research: boolean
  taxonomy: Taxonomy
}>()
const emit = defineEmits<{
  saved: [id: string, title: string, run: string | null, retryable: boolean]
  cancel: []
  busy: [value: boolean]
}>()
const editor = ref(editable(props.record))
const source = ref<AchievementInput['source']>('user_manual'),
  sourceId = ref<string>()
const doiMissingAbstract = ref(false)
const abstractInput = ref<{ focus: () => void }>()
const filePicker = ref<HTMLInputElement>()
const method = ref('manual'),
  doi = ref(''),
  excerpt = ref(''),
  error = ref(''),
  importError = ref(''),
  busy = ref(false)
const options = (key: string) =>
  props.taxonomy.dimensions.find((d) => d.dimension === key)?.values ?? []
function lock(value: boolean) {
  busy.value = value
  emit('busy', value)
}
async function prefill(file?: File) {
  if (busy.value) return
  importError.value = file ? pdfError(file) : doi.value.trim() ? '' : '请输入 DOI。'
  if (importError.value) return
  lock(true)
  try {
    const { data } = await (file
      ? productApi.importPdf(file)
      : productApi.importDoi(doi.value.trim()))
    const draft = importedFields(data)
    doiMissingAbstract.value = missingDoiAbstract(data)
    source.value = draft.source
    sourceId.value = draft.source_id
    excerpt.value = data.source === 'user_pdf' ? data.raw_excerpt : ''
    Object.assign(editor.value, {
      title: draft.title_original,
      description: draft.abstract_original,
      field: draft.primary_tech_field,
      trl: draft.trl ?? null,
      metrics: draft.key_metrics ?? [],
      url: draft.source_url ?? '',
      year: draft.publication_year,
      doi: draft.doi ?? '',
      type: draft.type,
      language: draft.language ?? '',
    })
    error.value = ''
  } catch (e) {
    importError.value = apiMessage(e, '未能导入论文。') + ' 可直接在下方手动填写。'
  } finally {
    lock(false)
  }
}
function selectFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) void prefill(file)
}
async function submit() {
  if (busy.value) return
  if (doiMissingAbstract.value && abstractTooShort(editor.value.description)) {
    error.value = ''
    abstractInput.value?.focus()
    return
  }
  error.value = validateEditor(editor.value, props.research)
  if (error.value) return
  const record = props.record
  lock(true)
  try {
    const result = record
      ? await submitEdit(productApi, record, editor.value)
      : props.research
        ? await productApi.createAchievement({
            ...achievementBody(editor.value),
            source: source.value,
            source_id: sourceId.value,
          })
        : await productApi.createDemand(demandBody(editor.value))
    if (typeof result === 'string') {
      error.value = result
      return
    }
    const { data } = result
    emit(
      'saved',
      'achievement_id' in data ? data.achievement_id : data.demand_id,
      editor.value.title,
      data.run_id,
      'dispatch_status' in data && data.dispatch_status === 'retryable',
    )
  } catch (e) {
    error.value =
      e instanceof ApiError && e.code === 50301
        ? '暂时无法确认保存结果，请先在「我的发布」中核对，避免重复提交。'
        : apiMessage(e)
  } finally {
    lock(false)
  }
}
function clearDraft() {
  editor.value = editable()
  doiMissingAbstract.value = false
  error.value = ''
  source.value = 'user_manual'
  sourceId.value = undefined
  excerpt.value = ''
  importError.value = ''
}
function addMetric() {
  editor.value.metrics.push({
    name: '',
    value: '',
    unit: '',
    ...(!props.research ? { operator: '>=' } : {}),
  })
}
</script>
<template>
  <section class="tool-panel editor">
    <div v-if="research && !record" class="import-area">
      <el-radio-group v-model="method" :disabled="busy" aria-label="录入方式"
        ><el-radio-button value="manual">手动填写</el-radio-button
        ><el-radio-button value="doi">导入 DOI</el-radio-button
        ><el-radio-button value="pdf">上传 PDF</el-radio-button></el-radio-group
      >
      <div v-if="method === 'doi'" class="action-row">
        <el-input
          v-model="doi"
          aria-label="论文 DOI"
          placeholder="10.… 或 https://doi.org/…"
          :disabled="busy"
          @keyup.enter="prefill()"
        /><el-button type="primary" :loading="busy" @click="prefill()">拉取论文</el-button>
      </div>
      <div v-if="method === 'pdf'" class="action-row">
        <el-button type="primary" :loading="busy" @click="filePicker?.click()"
          >选择论文 PDF</el-button
        >
        <input
          ref="filePicker"
          hidden
          type="file"
          accept=".pdf,application/pdf"
          aria-label="选择论文 PDF"
          :disabled="busy"
          @change="selectFile"
        /><span class="small-note">{{ busy ? '正在处理…' : '不超过 10 MB，提取前 3 页。' }}</span>
      </div>
      <p v-if="method !== 'manual'" class="small-note">导入会替换论文信息，请核对后再发布。</p>
      <el-alert v-if="importError" type="warning" :title="importError" :closable="false" />
      <p v-if="source !== 'user_manual'" class="small-note">
        已从 {{ source === 'openalex' ? 'OpenAlex' : 'PDF' }} 预填，尚未发布。<el-button
          link
          type="primary"
          :disabled="busy"
          @click="clearDraft"
          >清空草案</el-button
        >
      </p>
      <el-alert
        v-if="doiMissingAbstract && abstractTooShort(editor.description)"
        type="warning"
        title="OpenAlex 未提供摘要，请在「原文摘要」中手动补充至少 30 个字符后再发布。"
        :closable="false"
        show-icon
      />
      <details v-if="excerpt">
        <summary>查看提取原文</summary>
        {{ excerpt }}
      </details>
    </div>
    <el-form label-position="top" :disabled="busy" @submit.prevent="submit">
      <el-form-item label="标题" required><el-input v-model="editor.title" /></el-form-item>
      <div class="form-columns">
        <el-form-item label="主要技术领域" required
          ><el-select v-model="editor.field"
            ><el-option
              v-for="v in options('tech_field')"
              :key="v.code"
              :label="v.label"
              :value="v.code" /></el-select
        ></el-form-item>
        <el-form-item
          :label="research ? '技术成熟度（TRL）' : '要求的技术成熟度（TRL）'"
          :required="!research"
          ><el-select
            v-model="editor.trl"
            :clearable="research"
            :placeholder="research ? '待评估' : '请选择'"
            ><el-option v-for="n in 9" :key="n" :value="n" :label="`TRL ${n}`" /></el-select
        ></el-form-item>
      </div>
      <el-form-item :label="research ? '原文摘要' : '技术痛点'" required
        ><el-input
          ref="abstractInput"
          v-model="editor.description"
          type="textarea"
          :rows="5"
          :placeholder="research ? '至少 30 个字' : '请说明希望解决的技术问题'"
      /></el-form-item>
      <el-form-item v-if="!research" label="期望方案" required
        ><el-input v-model="editor.solution" type="textarea" :rows="3"
      /></el-form-item>
      <div class="form-columns">
        <el-form-item label="应用场景"
          ><el-select v-model="editor.scenarios" multiple clearable
            ><el-option
              v-for="v in options('application_scenario')"
              :key="v.code"
              :label="v.label"
              :value="v.code" /></el-select
        ></el-form-item>
        <el-form-item label="合作方式"
          ><el-select v-model="editor.modes" multiple clearable
            ><el-option
              v-for="v in options('cooperation_mode')"
              :key="v.code"
              :label="v.label"
              :value="v.code" /></el-select
        ></el-form-item>
      </div>
      <details :open="editor.metrics.length > 0" class="optional">
        <summary>{{ research ? '文献信息' : '预算与期限' }}及技术指标</summary>
        <div v-if="research" class="form-columns">
          <el-form-item label="来源链接"><el-input v-model="editor.url" type="url" /></el-form-item>
          <el-form-item label="DOI"><el-input v-model="editor.doi" /></el-form-item>
          <el-form-item label="发表年份"
            ><el-input-number v-model="editor.year" :min="1900" :max="2100" :precision="0"
          /></el-form-item>
          <el-form-item label="成果类型"
            ><el-select v-model="editor.type" :clearable="!record"
              ><el-option
                v-for="v in options('type')"
                :key="v.code"
                :value="v.code"
                :label="v.label" /></el-select
          ></el-form-item>
          <el-form-item label="文献语言"
            ><el-select v-model="editor.language" :clearable="!record" placeholder="自动识别"
              ><el-option
                v-for="v in options('language')"
                :key="v.code"
                :value="v.code"
                :label="v.label" /></el-select
          ></el-form-item>
        </div>
        <div v-else class="form-columns">
          <el-form-item label="预算范围"><el-input v-model="editor.budget" /></el-form-item>
          <el-form-item label="项目周期"><el-input v-model="editor.timeline" /></el-form-item>
          <el-form-item label="地区"
            ><el-select v-model="editor.region" :clearable="!record"
              ><el-option
                v-for="v in options('region')"
                :key="v.code"
                :value="v.code"
                :label="v.label" /></el-select
          ></el-form-item>
          <el-form-item :label="record ? '有效期至' : '有效期至（默认有效期 90 天，可自定义）'"
            ><el-input v-model="editor.until" type="date"
          /></el-form-item>
        </div>
        <div v-for="(metric, i) in editor.metrics" :key="i" class="metric-row action-row">
          <el-input v-model="metric.name" placeholder="指标名称" aria-label="指标名称" />
          <el-select
            v-if="!research"
            v-model="metric.operator"
            aria-label="比较方式"
            placeholder="="
            ><el-option v-for="op in ['>=', '<=', '=', '>', '<']" :key="op" :value="op"
          /></el-select>
          <el-input v-model="metric.value" placeholder="指标值" aria-label="指标值" /><el-input
            v-model="metric.unit"
            placeholder="单位"
            aria-label="单位"
          />
          <el-button @click="editor.metrics.splice(i, 1)">删除</el-button>
        </div>
        <el-button @click="addMetric">添加指标</el-button>
      </details>
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <div class="action-row">
        <el-button type="primary" native-type="submit" :loading="busy">{{
          record ? '保存修改' : '发布并匹配'
        }}</el-button><el-button v-if="record" @click="emit('cancel')">取消编辑</el-button
        ><span v-if="record" class="small-note">仅修改核心匹配字段时重新计算。</span>
      </div>
    </el-form>
  </section>
</template>
<style scoped>
.editor {
  max-width: 920px;
  overflow-wrap: anywhere;
}
.import-area {
  display: grid;
  gap: 12px;
  border-bottom: 1px solid var(--line);
  padding-bottom: 18px;
  margin-bottom: 18px;
}
.action-row .el-input,
.action-row .el-select {
  flex: 1 1 100px;
  min-width: 0;
}
.optional {
  margin-bottom: 20px;
}
.optional summary {
  cursor: pointer;
  color: var(--accent);
  margin-bottom: 14px;
}
.metric-row {
  margin-bottom: 10px;
}
.el-alert {
  margin-bottom: 12px;
}
input {
  max-width: 100%;
}
</style>
