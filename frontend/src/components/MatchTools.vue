<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { productApi } from '../api'
import { apiMessage } from '../api/message'
import { feedbackReasons, type FeedbackInput, type Ranking } from '../types'
const props = defineProps<{ matchId: string; ranking: Ranking }>()
const rating = ref<FeedbackInput['rating']>(),
  reasons = ref<FeedbackInput['reason_tags']>([]),
  comment = ref('')
const busy = ref(false),
  saved = ref(false),
  error = ref(''),
  exporting = ref(false)
onMounted(async () => {
  busy.value = true
  try {
    const { data } = await productApi.getFeedback(props.matchId)
    if (data) {
      rating.value = data.rating
      reasons.value = data.reason_tags
      comment.value = data.comment ?? ''
      saved.value = true
    }
  } catch {
    error.value = '无法读取已有反馈。重新提交将覆盖原评价。'
  } finally {
    busy.value = false
  }
})
async function submit() {
  if (!rating.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    await productApi.saveFeedback(props.matchId, {
      rating: rating.value,
      reason_tags: reasons.value,
      comment: comment.value.trim() || null,
    })
    saved.value = true
    ElMessage.success('反馈已保存')
  } catch (e) {
    error.value = apiMessage(e)
  } finally {
    busy.value = false
  }
}
function printReport(markdown: string) {
  // Print only the report. The detail page can include private contact details.
  const frame = document.createElement('iframe')
  frame.title = '评估单打印视图'
  frame.style.cssText = 'position:fixed;left:-10000px;width:800px;height:1px;border:0'
  document.body.append(frame)
  const target = frame.contentWindow!
  const text = target.document.createElement('pre')
  text.style.cssText = 'white-space:pre-wrap;overflow-wrap:anywhere;font:12pt/1.7 sans-serif'
  text.textContent = markdown
  target.document.body.append(text)
  target.onafterprint = () => frame.remove()
  window.setTimeout(() => frame.remove(), 120000)
  target.print()
}
async function exportReport(print: boolean) {
  if (exporting.value) return
  exporting.value = true
  try {
    const { data } = await productApi.exportMatch(props.matchId, props.ranking)
    if (print) {
      printReport(data.markdown)
      return
    }
    const link = document.createElement('a')
    link.href = URL.createObjectURL(
      new Blob([data.markdown], { type: 'text/markdown;charset=utf-8' }),
    )
    link.download = data.filename.endsWith('.md') ? data.filename : '评估单.md'
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000)
  } catch (e) {
    ElMessage.error(apiMessage(e, '无法导出评估单。'))
  } finally {
    exporting.value = false
  }
}
</script>
<template>
  <section class="tool-panel feedback">
    <div class="action-row">
      <strong>匹配反馈</strong>
      <el-radio-group v-model="rating" :disabled="busy" aria-label="匹配反馈">
        <el-radio-button value="useful">精准</el-radio-button
        ><el-radio-button value="neutral">一般</el-radio-button
        ><el-radio-button value="irrelevant">不相关</el-radio-button>
      </el-radio-group>
      <div class="action-row export">
        <el-button :disabled="exporting" @click="exportReport(false)">导出评估单</el-button
        ><el-button :disabled="exporting" @click="exportReport(true)">打印评估单</el-button>
      </div>
    </div>
    <template v-if="rating">
      <p v-if="rating === 'irrelevant' && !reasons.length" class="small-note">
        建议选择不相关的原因，可多选。
      </p>
      <el-checkbox-group v-model="reasons" :disabled="busy" aria-label="反馈原因"
        ><el-checkbox v-for="(text, code) in feedbackReasons" :key="code" :value="code">{{
          text
        }}</el-checkbox></el-checkbox-group
      >
      <div class="action-row">
        <el-input
          v-model="comment"
          :disabled="busy"
          maxlength="300"
          show-word-limit
          aria-label="补充说明"
          placeholder="补充说明（选填）"
        /><el-button type="primary" :loading="busy" @click="submit">{{
          saved ? '更新反馈' : '提交反馈'
        }}</el-button>
      </div>
    </template>
    <p v-if="error" role="status" class="small-note">{{ error }}</p>
  </section>
</template>
<style scoped>
.feedback {
  display: grid;
  gap: 10px;
  margin-bottom: 22px;
  padding: 16px 20px;
}
.export {
  margin-left: auto;
}
.el-input {
  flex: 1 1 180px;
}
@media (max-width: 760px) {
  .export {
    margin-left: 0;
    width: 100%;
  }
}
</style>
