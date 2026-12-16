<script setup lang="ts">
import { ref, watch, onMounted } from 'vue'
import { api } from '../api'
import { apiMessage } from '../api/message'
import { catalog, loadTaxonomy, labels } from '../catalog'
import { auth } from '../auth'
import type { Achievement, AchievementSummary, Demand, DemandSummary, ReviewStatus } from '../types'
const pool = ref(auth.isResearcher ? 'demands' : 'achievements')
const empty = () => ({
  keyword: '',
  field: '',
  mode: '',
  min: undefined as number | undefined,
  max: undefined as number | undefined,
  year: undefined as number | undefined,
  status: undefined as ReviewStatus | undefined,
})
const form = ref(empty()),
  applied = ref(empty()),
  page = ref(1),
  total = ref(0)
const items = ref<(AchievementSummary | DemandSummary)[]>([])
const error = ref(''),
  busy = ref(false),
  detail = ref<Achievement | Demand>(),
  drawer = ref(false),
  detailError = ref('')
const options = (name: string) =>
  catalog.taxonomy?.dimensions.find((d) => d.dimension === name)?.values ?? []
let request = 0,
  preview = 0
async function search() {
  const rev = ++request
  const f = applied.value
  items.value = []
  total.value = 0
  error.value = ''
  busy.value = true
  const params = {
    publication_status: 'published' as const,
    keyword: f.keyword.trim() || undefined,
    tech_field: f.field || undefined,
    cooperation_mode: f.mode || undefined,
    trl_min: f.min ?? undefined,
    trl_max: f.max ?? undefined,
    page: page.value,
    page_size: 10,
  }
  try {
    await loadTaxonomy()
    if (rev !== request) return
    const { data } = await (pool.value === 'achievements'
      ? api.getAchievements({
          ...params,
          publication_year: f.year ?? undefined,
          review_status: f.status || undefined,
        })
      : api.getDemands(params))
    if (rev !== request) return
    items.value = data.items.filter(
      (item) =>
        !('achievement_id' in item) ||
        !item.review_status ||
        ['pending', 'approved'].includes(item.review_status),
    )
    total.value = data.pagination.total
  } catch (e) {
    if (rev === request) error.value = apiMessage(e, '暂时无法读取公开资源。')
  } finally {
    if (rev === request) busy.value = false
  }
}
function apply() {
  if (form.value.min && form.value.max && form.value.min > form.value.max) {
    error.value = '最低成熟度不能高于最高成熟度。'
    return
  }
  applied.value = { ...form.value }
  page.value = 1
  void search()
}
function reset() {
  form.value = empty()
  apply()
}
async function show(item: AchievementSummary | DemandSummary) {
  const rev = ++preview
  drawer.value = true
  detail.value = undefined
  detailError.value = ''
  try {
    const { data } = await ('achievement_id' in item
      ? api.getAchievement(item.achievement_id)
      : api.getDemand(item.demand_id))
    if (rev !== preview) return
    if ('review_status' in data && !['pending', 'approved'].includes(data.review_status)) {
      detailError.value = '此成果暂未公开。'
      return
    }
    detail.value = data
  } catch (e) {
    if (rev === preview) detailError.value = apiMessage(e)
  }
}
watch(pool, reset)
onMounted(search)
</script>
<template>
  <section class="tool-panel resources">
    <div class="action-row">
      <h1>公开资源池</h1>
      <el-radio-group v-model="pool" aria-label="资源类型"
        ><el-radio-button value="achievements">科研成果</el-radio-button
        ><el-radio-button value="demands">企业需求</el-radio-button></el-radio-group
      >
    </div>
    <el-form class="filters" label-position="top" @submit.prevent="apply">
      <el-form-item label="关键词"
        ><el-input v-model="form.keyword" placeholder="搜索公开资料" clearable
      /></el-form-item>
      <el-form-item label="技术领域"
        ><el-select v-model="form.field" clearable placeholder="全部"
          ><el-option
            v-for="v in options('tech_field')"
            :key="v.code"
            :label="v.label"
            :value="v.code" /></el-select
      ></el-form-item>
      <el-form-item label="合作方式"
        ><el-select v-model="form.mode" clearable placeholder="全部"
          ><el-option
            v-for="v in options('cooperation_mode')"
            :key="v.code"
            :label="v.label"
            :value="v.code" /></el-select
      ></el-form-item>
      <el-form-item
        v-for="key in ['min', 'max'] as const"
        :key="key"
        :label="key === 'min' ? '最低成熟度' : '最高成熟度'"
        ><el-select v-model="form[key]" placeholder="不限" clearable
          ><el-option v-for="n in 9" :key="n" :value="n" :label="`TRL ${n}`" /></el-select
      ></el-form-item>
      <template v-if="pool === 'achievements'">
        <el-form-item label="发表年份"
          ><el-input-number
            v-model="form.year"
            :controls="false"
            :min="1900"
            :max="2100"
            :precision="0"
            placeholder="不限"
        /></el-form-item>
        <el-form-item label="审核状态"
          ><el-select v-model="form.status" clearable placeholder="全部公开"
            ><el-option value="approved" label="已通过" /><el-option
              value="pending"
              label="待审核" /></el-select
        ></el-form-item>
      </template>
      <el-form-item
        ><el-button type="primary" native-type="submit" :loading="busy">检索</el-button
        ><el-button @click="reset">重置</el-button></el-form-item
      >
    </el-form>
    <el-alert v-if="error" :title="error" type="warning" :closable="false" />
    <p v-else role="status">{{ busy ? '正在检索…' : `共 ${total} 条公开资料` }}</p>
    <article
      v-for="item in items"
      :key="'achievement_id' in item ? item.achievement_id : item.demand_id"
    >
      <button @click="show(item)">
        {{ 'achievement_id' in item ? item.title_original : item.title }}
      </button>
      <p class="small-note">
        {{
          'achievement_id' in item
            ? labels(
                'tech_field',
                item.tech_fields.map((t) => t.code),
              )
            : labels('tech_field', item.tech_fields)
        }}
        · TRL {{ ('achievement_id' in item ? item.trl : item.required_trl) ?? '待评估' }}
      </p>
      <p>
        {{
          'achievement_id' in item
            ? item.capability_profile_zh || item.abstract_preview
            : item.pain_point
        }}
      </p>
    </article>
    <el-pagination
      v-if="total > 10"
      v-model:current-page="page"
      :total="total"
      :pager-count="5"
      layout="prev,pager,next"
      @current-change="search"
    />
    <el-drawer v-model="drawer" title="资源详情" size="min(92vw,560px)">
      <p v-if="!detail">{{ detailError || '正在读取详情…' }}</p>
      <template v-else>
        <h2>{{ 'achievement_id' in detail ? detail.title_original : detail.title }}</h2>
        <p>{{ 'achievement_id' in detail ? detail.abstract_original : detail.pain_point }}</p>
        <p v-if="'demand_id' in detail">期望方案：{{ detail.expected_solution }}</p>
        <p>应用场景：{{ labels('application_scenario', detail.application_scenarios) }}</p>
        <p>合作方式：{{ labels('cooperation_mode', detail.cooperation_modes ?? []) }}</p>
      </template>
    </el-drawer>
  </section>
</template>
<style scoped>
.resources {
  overflow-wrap: anywhere;
}
.filters {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(190px, 100%), 1fr));
  align-items: end;
  gap: 0 14px;
  margin-top: 20px;
}
.filters .el-input-number {
  width: 100%;
}
article {
  padding: 18px 0;
  border-top: 1px solid var(--line);
}
article button {
  text-align: left;
  background: none;
  border: 0;
  padding: 0;
  color: var(--accent);
  font-size: 17px;
  font-weight: 600;
  cursor: pointer;
}
article button:hover {
  text-decoration: underline;
}
p {
  margin: 6px 0 12px;
}
</style>
