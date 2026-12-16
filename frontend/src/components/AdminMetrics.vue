<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { productApi } from '../api'
import { apiMessage } from '../api/message'
const props = defineProps<{ model?: boolean }>()
const fields = ref<{ label: string; value: string }[]>([]),
  error = ref(''),
  busy = ref(false)
const labels: Record<string, string> = {
  achievement_count: '成果总数',
  achievements: '成果',
  total_achievements: '成果总数',
  needs_review: '待复核',
  needs_review_count: '待复核',
  total: '总数',
  demands: '需求',
  total_demands: '需求总数',
  demand_count: '需求总数',
  matches: '匹配',
  total_matches: '匹配总数',
  match_count: '匹配总数',
  intents: '意向',
  intent_stats: '意向',
  intent_by_status: '意向',
  feedback: '反馈',
  feedback_stats: '反馈',
  feedback_by_rating: '反馈',
  pipeline_runs_24h: '近 24 小时任务',
  expressed: '已表达',
  confirmed: '已确认',
  declined: '已拒绝',
  closed: '已关闭',
  useful: '精准',
  neutral: '一般',
  irrelevant: '不相关',
  running: '执行中',
  failed: '失败',
  partial: '部分成功',
  success: '成功',
  enabled: '重排开关',
  reranker_enabled: '重排开关',
  model: '模型',
  model_name: '模型名称',
  version: '版本',
  model_version: '模型版本',
  metrics: '评测指标',
  offline_metrics: '离线评测',
  feedback_metrics: '反馈重训',
}
// The frozen contract describes metric groups, not the individual keys. Preserve new server metrics.
function metrics(data: Record<string, unknown>, group = ''): { label: string; value: string }[] {
  return Object.entries(data).flatMap(([key, value]) => {
    const label = [group, labels[key.toLowerCase()] ?? key].filter(Boolean).join(' / ')
    if (value && typeof value === 'object') return metrics(value as Record<string, unknown>, label)
    return [
      {
        label,
        value:
          value == null
            ? '暂无'
            : typeof value === 'boolean'
              ? value
                ? '启用'
                : '关闭'
              : String(value),
      },
    ]
  })
}
async function load() {
  busy.value = true
  error.value = ''
  try {
    const { data } = await (props.model ? productApi.rerankerStatus() : productApi.overview())
    fields.value = metrics(data)
  } catch (e) {
    error.value = apiMessage(e)
  } finally {
    busy.value = false
  }
}
onMounted(load)
</script>
<template>
  <section class="tool-panel">
    <div class="action-row">
      <h2>{{ model ? '领域重排模型' : '系统概览' }}</h2>
      <el-button :loading="busy" size="small" @click="load">刷新</el-button>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <dl v-else>
      <div v-for="field in fields" :key="field.label">
        <dt>{{ field.label }}</dt>
        <dd>{{ field.value }}</dd>
      </div>
    </dl>
  </section>
</template>
<style scoped>
dl {
  display: grid;
  gap: 14px;
  grid-template-columns: repeat(auto-fit, minmax(min(165px, 100%), 1fr));
  margin: 14px 0 0;
}
dl div {
  border-left: 3px solid var(--el-color-primary-light-7);
  padding-left: 12px;
  overflow-wrap: anywhere;
}
dt {
  color: var(--muted);
  font-size: 13px;
}
dd {
  font-weight: 600;
  font-size: 18px;
  margin: 0;
}
</style>
