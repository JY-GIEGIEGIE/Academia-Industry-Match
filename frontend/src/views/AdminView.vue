<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { productApi, ApiError } from '../api'
import { apiMessage } from '../api/message'
import { catalog, label, loadTaxonomy } from '../catalog'
import type { AdminRun, ReviewItem, ReviewStatus, ReviewInput } from '../types'
import AdminMetrics from '../components/AdminMetrics.vue'

const tab = ref('review'),
  status = ref<ReviewStatus>('needs_review'),
  runStatus = ref<'partial' | 'failed' | 'running'>('failed')
const reviewLabels = {
  needs_review: '待复核',
  pending: '待审核',
  approved: '已通过',
  rejected: '已驳回',
}
const runLabels = { failed: '失败', partial: '部分成功', running: '执行中' }
const page = ref(1),
  total = ref(0),
  busy = ref(false),
  saving = ref(false),
  error = ref(''),
  formError = ref('')
const reviews = ref<ReviewItem[]>([]),
  runs = ref<AdminRun[]>([]),
  selected = ref<ReviewItem>()
const field = ref(''),
  trl = ref<number>(),
  note = ref('')
const retryIds = ref<Record<string, string>>({})
const fields = computed(
  () => catalog.taxonomy?.dimensions.find((t) => t.dimension === 'tech_field')?.values ?? [],
)
function primary(row: ReviewItem) {
  return row.primary_tech_field ?? row.tech_fields?.find((t) => t.is_primary)?.code ?? ''
}
let revision = 0
async function load() {
  const request = ++revision
  busy.value = true
  error.value = ''
  reviews.value = []
  runs.value = []
  try {
    if (tab.value === 'review') {
      const [{ data }] = await Promise.all([
        productApi.reviewQueue(status.value, page.value),
        loadTaxonomy(),
      ])
      if (request !== revision) return
      reviews.value = data.items
      total.value = data.pagination.total
    } else {
      const { data } = await productApi.adminRuns(runStatus.value, page.value)
      if (request !== revision) return
      runs.value = data.items
      total.value = data.pagination.total
    }
    if (page.value > 1 && (page.value - 1) * 20 >= total.value) page.value--
  } catch (e) {
    if (request === revision) {
      error.value = apiMessage(e)
      total.value = 0
    }
  } finally {
    if (request === revision) busy.value = false
  }
}
watch(
  [tab, status, runStatus],
  () => {
    page.value = 1
  },
  { flush: 'sync' },
)
watch([tab, status, runStatus, page], load, { immediate: true })
function open(row: ReviewItem) {
  selected.value = row
  field.value = primary(row)
  trl.value = row.trl ?? undefined
  note.value = row.review_note ?? ''
  formError.value = ''
}
async function review(review_status: ReviewInput['review_status']) {
  const item = selected.value
  if (!item || saving.value) return
  saving.value = true
  formError.value = ''
  try {
    const { data } = await productApi.review(item.achievement_id, {
      review_status,
      primary_tech_field: field.value && field.value !== primary(item) ? field.value : undefined,
      trl: trl.value && trl.value !== item.trl ? trl.value : undefined,
      review_note: note.value.trim() || undefined,
    })
    selected.value = undefined
    ElMessage.success(data?.run_id ? `审核已保存，重算任务：${data.run_id}` : '审核已保存')
    await load()
  } catch (e) {
    formError.value = apiMessage(e)
  } finally {
    saving.value = false
  }
}
async function retry(row: AdminRun) {
  if (saving.value || !['partial', 'failed'].includes(row.status) || retryIds.value[row.run_id])
    return
  const accepted = await ElMessageBox.confirm('将创建新任务并保留原任务记录。', '确认重跑', {
    confirmButtonText: '重跑',
    cancelButtonText: '取消',
  }).then(
    () => true,
    () => false,
  )
  if (!accepted) return
  saving.value = true
  try {
    const { data } = await productApi.adminRetry(row.run_id)
    retryIds.value[row.run_id] = data.new_run_id
    ElMessage.success(`已投递新任务：${data.new_run_id}`)
  } catch (e) {
    ElMessage.error(
      e instanceof ApiError && e.code === 40901 ? '任务状态已变化，请刷新列表。' : apiMessage(e),
    )
  } finally {
    saving.value = false
  }
}
</script>
<template>
  <h1>管理后台</h1>
  <el-tabs v-model="tab"
    ><el-tab-pane label="成果审核" name="review" /><el-tab-pane label="系统运维" name="operations"
  /></el-tabs>
  <div class="admin-grid">
    <AdminMetrics v-if="tab === 'operations'" />
    <section class="tool-panel">
      <div class="action-row">
        <h2>{{ tab === 'review' ? '审核队列' : '匹配任务' }}</h2>
        <el-select v-if="tab === 'review'" v-model="status" aria-label="审核状态"
          ><el-option v-for="(text, key) in reviewLabels" :key="key" :value="key" :label="text"
        /></el-select>
        <el-select v-else v-model="runStatus" aria-label="执行状态"
          ><el-option v-for="(text, key) in runLabels" :key="key" :value="key" :label="text"
        /></el-select>
        <el-button :loading="busy" @click="load">刷新</el-button>
      </div>
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <el-table
        v-else-if="tab === 'review'"
        v-loading="busy"
        :data="reviews"
        row-key="achievement_id"
      >
        <el-table-column prop="title_original" label="成果标题" min-width="195" />
        <el-table-column label="技术领域" min-width="136"
          ><template #default="{ row }">{{
            label('tech_field', primary(row))
          }}</template></el-table-column
        >
        <el-table-column label="TRL" width="70"
          ><template #default="{ row }">{{ row.trl ?? '待评估' }}</template></el-table-column
        >
        <el-table-column fixed="right" label="操作" width="84"
          ><template #default="{ row }"
            ><el-button type="primary" link @click="open(row)">审核</el-button></template
          ></el-table-column
        >
      </el-table>
      <el-table v-else v-loading="busy" :data="runs" row-key="run_id">
        <el-table-column label="任务编号" prop="run_id" min-width="160" />
        <el-table-column label="对象" prop="object_id" min-width="135" />
        <el-table-column label="投递状态" prop="dispatch_status" min-width="100" />
        <el-table-column label="阶段 / 错误摘要" min-width="175"
          ><template #default="{ row }">{{
            row.error_summary || row.step_message || row.stage || '暂无'
          }}</template></el-table-column
        >
        <el-table-column label="重跑" width="145"
          ><template #default="{ row }"
            ><span v-if="retryIds[row.run_id]">新任务：{{ retryIds[row.run_id] }}</span
            ><el-button
              v-else-if="['partial', 'failed'].includes(row.status)"
              :disabled="saving"
              @click="retry(row)"
              >重跑</el-button
            ><span v-else>执行中</span></template
          ></el-table-column
        >
      </el-table>
      <el-pagination
        v-if="total > 20"
        v-model:current-page="page"
        :page-size="20"
        :total="total"
        layout="prev,pager,next"
        :pager-count="5"
      />
    </section>
    <AdminMetrics v-if="tab === 'operations'" model />
  </div>
  <el-drawer
    v-if="selected"
    :model-value="true"
    title="成果审核"
    size="min(94vw,560px)"
    :show-close="!saving"
    :close-on-click-modal="false"
    :close-on-press-escape="!saving"
    @close="selected = undefined"
  >
    <h2>{{ selected.title_original }}</h2>
    <p>
      {{
        selected.abstract_original ||
        selected.abstract_preview ||
        selected.capability_profile_zh ||
        '暂无摘要'
      }}
    </p>
    <el-form label-position="top" :disabled="saving">
      <el-form-item label="主要技术领域"
        ><el-select v-model="field"
          ><el-option
            v-for="v in fields"
            :key="v.code"
            :label="v.label"
            :value="v.code" /></el-select
      ></el-form-item>
      <el-form-item label="技术成熟度"
        ><el-select v-model="trl" placeholder="待评估"
          ><el-option v-for="n in 9" :key="n" :value="n" :label="`TRL ${n}`" /></el-select
      ></el-form-item>
      <el-form-item label="审核意见"
        ><el-input v-model="note" type="textarea" :rows="4" maxlength="500" show-word-limit
      /></el-form-item>
      <el-alert v-if="formError" type="error" :title="formError" :closable="false" />
      <div class="action-row">
        <el-button type="primary" @click="review('approved')">通过</el-button
        ><el-button plain type="danger" @click="review('rejected')">驳回</el-button
        >修改领域或成熟度会触发重算。
      </div>
    </el-form>
  </el-drawer>
</template>
<style scoped>
.admin-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 20px;
}
.action-row {
  margin-bottom: 16px;
}
.el-select {
  width: 150px;
}
.el-form .el-select {
  width: 100%;
}
p {
  margin: 14px 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.el-pagination {
  margin-top: 16px;
}
</style>
