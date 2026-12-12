import { computed, reactive, readonly, ref } from 'vue'
import { api, ApiError, productApi, apiMode } from './api'
import { HttpApi } from './api/http'
import { getAccessToken, setAccessToken } from './api/session'
import type { User, Registration, ProfileFields, LoginData, ApiResponse } from './types'

const token = ref<string | null>(getAccessToken())
const user = ref<User | null>(null)
const initialized = ref(false)
const sessionExpired = ref(false)
let sessionRevision = 0
let loginRevision = 0
let restoreRequest: Promise<void> | undefined

export const auth = readonly(
  reactive({
    token,
    user,
    initialized,
    sessionExpired,
    isAuthenticated: computed(() => token.value !== null && user.value !== null),
    isAdmin: computed(() => user.value?.role === 'admin'),
    isResearcher: computed(() => user.value?.role === 'researcher'),
    isEnterprise: computed(() => user.value?.role === 'enterprise'),
  }),
)

export function login(username: string, password: string) {
  return authenticate(api.login(username, password))
}
export function register(body: Registration) {
  return authenticate(productApi.register(body))
}
export async function updateProfile(fields: ProfileFields) {
  const revision = sessionRevision
  const { data } = await productApi.updateProfile(fields)
  if (revision === sessionRevision && user.value) {
    user.value = { ...user.value, display_name: data.display_name, organization: data.organization }
  }
}
export const unread = ref(0)
let unreadRevision = 0
export async function refreshUnread() {
  const request = ++unreadRevision
  if (!auth.isAuthenticated || auth.isAdmin || apiMode === 'mock') {
    unread.value = 0
    return
  }
  try {
    const { data } = await productApi.unreadCount()
    if (request === unreadRevision) unread.value = data.pending_confirm_count
  } catch {
    if (request === unreadRevision) unread.value = 0
  }
}
async function authenticate(result: Promise<ApiResponse<LoginData>>) {
  const attempt = ++loginRevision
  const response = await result
  if (attempt === loginRevision) {
    sessionRevision++
    token.value = response.data.token
    setAccessToken(token.value)
    user.value = response.data.user
    sessionExpired.value = false
    initialized.value = true
  }
  return response.data.user
}

export function restoreSession(): Promise<void> {
  if (initialized.value) return Promise.resolve()
  if (!token.value) {
    initialized.value = true
    return Promise.resolve()
  }
  const attempt = sessionRevision
  restoreRequest ??= api
    .me()
    .then(({ data }) => {
      if (attempt === sessionRevision) user.value = data
    })
    .catch((error: unknown) => {
      if (attempt === sessionRevision) {
        clearSession(error instanceof ApiError && error.httpStatus === 401)
      }
    })
    .finally(() => {
      if (attempt === sessionRevision) initialized.value = true
      restoreRequest = undefined
    })
  return restoreRequest
}

export function logout() {
  loginRevision++
  clearSession()
}

function clearSession(expired = false) {
  sessionRevision++
  unreadRevision++
  unread.value = 0
  setAccessToken(null)
  sessionExpired.value = expired
  token.value = null
  user.value = null
  initialized.value = true
}

if (api instanceof HttpApi) {
  api.onUnauthorized((requestToken) => {
    if (requestToken && requestToken === token.value) clearSession(true)
  })
}
