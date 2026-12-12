<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { ApiError, productApi } from '../api'
import { apiMessage } from '../api/message'
import { auth, logout, register, updateProfile } from '../auth'
import { loadTaxonomy } from '../catalog'
import type { Feedback, ProfileFields, Registration, Taxonomy } from '../types'
import { recommendationsRoute } from '../utils/recommendationsRoute'

const props = defineProps<{ registerMode?: boolean; redirect?: string }>()
const emit = defineEmits<{ close: [] }>()
const router = useRouter()
const tab = ref('profile'),
  error = ref(''),
  busy = ref(false),
  ready = ref(false)
const account = reactive({
  username: '',
  password: '',
  current: '',
  role: 'researcher' as Registration['role'],
  industry: '',
  region: '',
})
const fields = reactive<ProfileFields>({
  display_name: '',
  organization: '',
  contact_email: null,
  contact_phone: null,
})
const taxonomy = ref<Taxonomy>()
const history = ref<Feedback[]>([]),
  page = ref(1),
  total = ref(0)
const ratings = { useful: '精准', neutral: '一般', irrelevant: '不相关' }
let revision = 0
async function load() {
  const request = ++revision
  error.value = ''
  if (props.registerMode) {
    ready.value = true
    taxonomy.value = await loadTaxonomy().catch(() => undefined)
    return
  }
  if (tab.value === 'password' || (tab.value === 'profile' && ready.value)) return
  busy.value = true
  try {
    if (tab.value === 'history') {
      const { data } = await productApi.myFeedback(page.value)
      if (request !== revision) return
      history.value = data.items
      total.value = data.pagination.total
    } else {
      const { data } = await productApi.profile()
      if (request !== revision) return
      fields.display_name = data.display_name
      fields.organization = data.organization
      fields.contact_email = data.contact_email
      fields.contact_phone = data.contact_phone
      ready.value = true
    }
  } catch (e) {
    if (request === revision) error.value = apiMessage(e)
  } finally {
    if (request === revision) busy.value = false
  }
}
onMounted(load)
async function submit() {
  if (busy.value) return
  error.value = ''
  const session = auth.token
  busy.value = true
  try {
    if (tab.value === 'password') {
      if (!account.current || account.password.length < 6 || account.password === account.current) {
        error.value = '请填写原密码，新密码需为 6–64 位且与原密码不同。'
        return
      }
      await productApi.changePassword(account.current, account.password)
      if (auth.token !== session) return
      logout()
      ElMessage.success('密码已修改，请重新登录。')
      await router.replace('/login')
    } else {
      const body = {
        display_name: fields.display_name.trim(),
        organization: fields.organization.trim(),
        contact_email: fields.contact_email?.trim() || null,
        contact_phone: fields.contact_phone?.trim() || null,
      }
      if (!body.display_name || !body.organization) {
        error.value = '请填写显示名和所属机构。'
        return
      }
      if (!body.contact_email && !body.contact_phone) {
        error.value = '请至少填写一种联系方式。'
        return
      }
      if (body.contact_phone && body.contact_phone.length < 6) {
        error.value = '电话需为 6–32 个字符。'
        return
      }
      if (props.registerMode) {
        const { username, password, role, industry, region } = account
        if (username.trim().length < 3 || password.length < 6) {
          error.value = '用户名需为 3–32 位，密码需为 6–64 位。'
          return
        }
        const user = await register({
          ...body,
          username: username.trim(),
          password,
          role,
          ...(role === 'enterprise'
            ? { industry: industry || undefined, region: region || undefined }
            : {}),
        })
        await router.replace(props.redirect ?? recommendationsRoute(user.role))
      } else {
        await updateProfile(body)
        ElMessage.success('资料已保存')
      }
    }
    emit('close')
  } catch (e) {
    error.value =
      e instanceof ApiError && e.code === 40901
        ? '用户名已被使用。'
        : e instanceof ApiError && e.code === 40001
          ? '请核对原密码。'
          : apiMessage(e)
  } finally {
    busy.value = false
  }
}
function changeTab() {
  account.password = ''
  account.current = ''
  void load()
}
function viewFeedback(id: string) {
  emit('close')
  void router.push({ name: 'match-detail', params: { id } })
}
</script>
<template>
  <el-dialog
    :model-value="true"
    :title="registerMode ? '注册账号' : auth.user?.username"
    width="min(94vw, 560px)"
    top="6vh"
    :close-on-click-modal="false"
    :close-on-press-escape="!busy"
    :show-close="!busy"
    @close="emit('close')"
  >
    <el-tabs v-if="!registerMode" v-model="tab" @tab-change="changeTab">
      <el-tab-pane label="个人资料" name="profile" :disabled="busy" /><el-tab-pane
        label="修改密码"
        name="password"
        :disabled="busy"
      /><el-tab-pane label="我的反馈" name="history" :disabled="busy" />
    </el-tabs>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <template v-if="tab === 'history'">
      <el-table v-loading="busy" :data="history"
        ><el-table-column label="评价" width="75"
          ><template #default="{ row }">{{
            ratings[(row as Feedback).rating]
          }}</template></el-table-column
        ><el-table-column prop="comment" label="补充说明" /><el-table-column width="100"
          ><template #default="{ row }"
            ><el-button link type="primary" @click="viewFeedback(row.match_id)"
              >查看匹配</el-button
            ></template
          ></el-table-column
        ></el-table
      >
      <el-pagination
        v-model:current-page="page"
        :total="total"
        layout="prev,pager,next"
        @current-change="load"
      />
    </template>
    <el-form
      v-else-if="ready || tab === 'password'"
      label-position="top"
      :disabled="busy"
      @submit.prevent="submit"
    >
      <template v-if="registerMode">
        <el-form-item label="账号角色"
          ><el-radio-group v-model="account.role"
            ><el-radio-button value="researcher">科研用户</el-radio-button
            ><el-radio-button value="enterprise">企业用户</el-radio-button></el-radio-group
          ></el-form-item
        >
        <el-form-item label="用户名" required
          ><el-input
            v-model="account.username"
            maxlength="32"
            autocomplete="username"
            placeholder="3–32 位"
        /></el-form-item>
      </template>
      <el-form-item v-if="tab === 'password'" label="原密码" required
        ><el-input v-model="account.current" type="password" autocomplete="current-password"
      /></el-form-item>
      <el-form-item
        v-if="registerMode || tab === 'password'"
        :label="registerMode ? '密码' : '新密码'"
        required
        ><el-input
          v-model="account.password"
          type="password"
          maxlength="64"
          autocomplete="new-password"
          placeholder="6–64 位"
          show-password
      /></el-form-item>
      <template v-if="tab === 'profile'">
        <div class="form-columns">
          <el-form-item label="显示名" required
            ><el-input v-model="fields.display_name"
          /></el-form-item>
          <el-form-item label="所属机构" required
            ><el-input v-model="fields.organization"
          /></el-form-item>
          <template v-if="registerMode && account.role === 'enterprise' && taxonomy">
            <el-form-item
              v-for="key in ['industry', 'region'] as const"
              :key="key"
              :label="key === 'industry' ? '行业' : '地区'"
              ><el-select v-model="account[key]" clearable placeholder="选填"
                ><el-option
                  v-for="item in taxonomy.dimensions.find((d) => d.dimension === key)?.values"
                  :key="item.code"
                  :value="item.code"
                  :label="item.label" /></el-select
            ></el-form-item>
          </template>
          <el-form-item label="邮箱"
            ><el-input v-model="fields.contact_email" type="email" autocomplete="email"
          /></el-form-item>
          <el-form-item label="电话"
            ><el-input v-model="fields.contact_phone" maxlength="32" type="tel" autocomplete="tel"
          /></el-form-item>
        </div>
        <p class="small-note">邮箱和电话至少填一项。双方确认合作后，对方可查看你的联系资料。</p>
      </template>
      <el-button class="submit-account" type="primary" native-type="submit" :loading="busy">{{
        registerMode ? '注册并登录' : tab === 'profile' ? '保存资料' : '修改密码并重新登录'
      }}</el-button>
    </el-form>
    <el-button v-else :loading="busy" @click="load">重新读取资料</el-button>
  </el-dialog>
</template>
<style scoped>
.submit-account {
  margin-top: 16px;
}
</style>
