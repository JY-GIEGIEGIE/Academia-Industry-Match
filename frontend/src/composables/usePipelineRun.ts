import { computed, getCurrentScope, onScopeDispose, ref } from 'vue'
import { api, ApiError } from '../api'
import type { PipelineRun } from '../types'

type FinishedStatus = 'success' | 'partial'
type Phase = 'idle' | 'queued' | 'paused' | 'unavailable' | PipelineRun['status']
interface Options {
  pollInterval?: number
  timeout?: number
  fetcher?: (id: string) => Promise<PipelineRun>
  retryer?: (id: string) => Promise<unknown>
  onFinished?: (status: FinishedStatus) => void
}

export function usePipelineRun({
  pollInterval = 2000,
  timeout = 60000,
  fetcher = async (id) => (await api.getPipelineRun(id)).data,
  retryer = (id) => api.retryPipelineRun(id),
  onFinished,
}: Options = {}) {
  const phase = ref<Phase>('idle')
  const querying = ref(false)
  const message = ref('')
  const retrying = ref(false)
  const retryMessage = ref('')
  const retryAvailable = ref(false)
  const runId = ref<string>()
  const runInfo = ref<PipelineRun>()
  const canRetry = computed(() =>
    Boolean(runId.value && phase.value === 'unavailable' && retryAvailable.value),
  )
  let pollTimer: ReturnType<typeof setTimeout> | undefined
  let deadlineTimer: ReturnType<typeof setTimeout> | undefined
  let startedAt = 0
  let revision = 0

  function clearTimers() {
    clearTimeout(pollTimer)
    clearTimeout(deadlineTimer)
    pollTimer = deadlineTimer = undefined
  }

  function stop() {
    revision++
    runInfo.value = undefined
    runId.value = undefined
    querying.value = false
    retrying.value = false
    retryMessage.value = ''
    clearTimers()
  }

  async function query(id: string, automatic: boolean) {
    if (querying.value) return
    const request = revision
    const queriedAt = Date.now()
    querying.value = true
    let finished: FinishedStatus | undefined
    try {
      const run = await fetcher(id)
      if (request !== revision) return
      runInfo.value = run
      retryAvailable.value = false
      phase.value = run.status === 'running' && !automatic ? 'paused' : run.status
      message.value = ''
      if (run.status === 'success' || run.status === 'partial') finished = run.status
    } catch (error) {
      if (request !== revision) return
      const notFound = error instanceof ApiError && error.httpStatus === 404
      retryAvailable.value = notFound
      phase.value =
        notFound && automatic && Date.now() - startedAt < 10000 ? 'queued' : 'unavailable'
      message.value = notFound
        ? '暂未查询到匹配任务，请稍后刷新状态。'
        : '查询匹配状态失败，请稍后刷新。'
    } finally {
      if (request === revision) querying.value = false
    }
    if (automatic && (phase.value === 'running' || phase.value === 'queued')) {
      const delay = Math.max(0, pollInterval - (Date.now() - queriedAt))
      pollTimer = setTimeout(() => void query(id, true), delay)
    } else {
      clearTimers()
      if (finished) onFinished?.(finished)
    }
  }

  function start(id: string, retryable = false) {
    stop()
    runId.value = id
    if (retryable) {
      phase.value = 'unavailable'
      retryAvailable.value = true
      message.value = '匹配任务待重试，请重新投递匹配任务。'
      return
    }
    startedAt = Date.now()
    phase.value = 'queued'
    message.value = ''
    retryAvailable.value = false
    deadlineTimer = setTimeout(() => {
      revision++
      clearTimers()
      querying.value = false
      phase.value = 'paused'
    }, timeout)
    void query(id, true)
  }

  async function refresh() {
    if (
      runId.value &&
      !retrying.value &&
      !querying.value &&
      ['paused', 'unavailable', 'failed'].includes(phase.value)
    ) {
      retryMessage.value = ''
      await query(runId.value, false)
    }
  }

  async function retry() {
    const id = runId.value
    if (!id || !canRetry.value || querying.value || retrying.value) return
    const request = revision
    retrying.value = true
    retryMessage.value = ''
    try {
      await retryer(id)
      if (request === revision) start(id)
    } catch (error) {
      if (request !== revision) return
      if (error instanceof ApiError && error.httpStatus === 409) {
        retryMessage.value = '任务可能已启动或暂不可重新投递，正在核对状态。'
        await query(id, false)
        if (request === revision) {
          retryMessage.value = '任务可能已启动或暂不可重新投递，请查看当前状态。'
        }
      } else {
        retryMessage.value = '重新投递失败，请稍后重试。'
      }
    } finally {
      if (request === revision) retrying.value = false
    }
  }

  if (getCurrentScope()) onScopeDispose(stop)
  return {
    runInfo,
    phase,
    message,
    querying,
    retrying,
    retryMessage,
    canRetry,
    start,
    stop,
    refresh,
    retry,
  }
}
