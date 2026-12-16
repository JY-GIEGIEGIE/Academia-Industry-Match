<script setup lang="ts">
import { computed, watch } from 'vue'
import { usePipelineRun } from '../composables/usePipelineRun'
import { auth } from '../auth'
import { recommendationsRoute } from '../utils/recommendationsRoute'

const props = defineProps<{
  runId: string
  retryable?: boolean
  objectId: string
  title: string
}>()
const emit = defineEmits<{ finished: [] }>()
const steps: Record<string, string> = {
  queued: '排队中',
  extracting: '抽取技术信息',
  embedding: '生成语义向量',
  matching_b2: '基础匹配',
  reranking: '领域重排',
  matching_p1: '精排与风险分析',
  done: '任务完成',
}
const {
  runInfo,
  phase,
  message,
  querying,
  retrying,
  retryMessage,
  canRetry,
  start,
  refresh,
  retry,
} = usePipelineRun({
  onFinished: () => emit('finished'),
})
watch(
  () => props.runId,
  (id) => start(id, props.retryable),
  { immediate: true },
)
const recommendations = computed(() => {
  const route = recommendationsRoute(auth.isResearcher ? 'researcher' : 'enterprise')
  return { ...route, query: { ...route.query, object: props.objectId } }
})

const status = computed(() => {
  switch (phase.value) {
    case 'running':
      return { type: 'info', title: '匹配引擎执行中，请稍候…' } as const
    case 'success':
      return { type: 'success', title: '匹配已完成' } as const
    case 'partial':
      return { type: 'warning', title: '基础匹配已完成，部分精排已回退至基础结果' } as const
    case 'failed':
      return { type: 'error', title: '匹配任务执行失败，请联系管理员重跑。' } as const
    case 'paused':
      return { type: 'warning', title: '匹配状态查询已暂停' } as const
    case 'unavailable':
      return { type: 'warning', title: message.value } as const
    default:
      return { type: 'info', title: '任务排队启动中…' } as const
  }
})
</script>

<template>
  <section class="tool-panel run-tracker">
    <h2>匹配任务状态</h2>
    <p>{{ title }}</p>
    <p v-if="phase === 'failed' || phase === 'partial'" class="small-note">任务编号：{{ runId }}</p>
    <div aria-live="polite">
      <el-alert :title="status.title" :type="status.type" :closable="false" show-icon />
    </div>
    <div v-if="runInfo" aria-live="polite">
      <p>{{ runInfo.step ? steps[runInfo.step] : '' }} {{ runInfo.step_message }}</p>
      <el-progress v-if="runInfo.progress != null" :percentage="runInfo.progress" />
      <p v-else class="small-note">暂无进度</p>
    </div>
    <p v-if="retryMessage" class="small-note" role="status">{{ retryMessage }}</p>
    <el-button
      v-if="phase === 'success' || phase === 'partial'"
      tag="router-link"
      type="primary"
      :to="recommendations"
    >
      前往查看推荐结果
    </el-button>
    <div
      v-else-if="phase === 'paused' || phase === 'unavailable' || phase === 'failed'"
      class="run-actions"
    >
      <el-button :loading="querying" :disabled="retrying" @click="refresh">
        手动刷新状态
      </el-button>
      <el-button v-if="canRetry" :loading="retrying" :disabled="querying" @click="retry">
        重新投递匹配任务
      </el-button>
    </div>
  </section>
</template>

<style scoped>
.run-tracker {
  display: grid;
  gap: 10px;
  overflow-wrap: anywhere;
}
.run-tracker p {
  color: var(--muted);
}
.run-tracker .el-button {
  justify-self: start;
}
.run-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.run-actions .el-button {
  margin-left: 0;
}
</style>
