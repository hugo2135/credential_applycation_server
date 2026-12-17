import axios from 'axios'
import { useAuthStore } from '@/stores/auth'
import router from '@/router'

const http = axios.create({ baseURL: '/api/admin' })

http.interceptors.request.use((config) => {
  const store = useAuthStore()
  if (store.token) {
    config.headers.Authorization = `Bearer ${store.token}`
  }
  return config
})

http.interceptors.response.use(
  (res) => {
    // 有操作就續期：token 快到期時後端會附一張新的（登入起算最多 12 小時）
    const refreshed = res.headers['x-refreshed-token']
    if (refreshed) useAuthStore().setToken(refreshed)
    return res
  },
  (error) => {
    if (error.response?.status === 401) {
      useAuthStore().logout()
      router.push('/admin/login')
    }
    return Promise.reject(error)
  },
)

export default http
