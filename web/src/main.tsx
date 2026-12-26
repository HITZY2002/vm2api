import { StrictMode } from 'react'
import ReactDOM from 'react-dom/client'
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query'
import {
  RouterProvider,
  createHashHistory,
  createRouter,
} from '@tanstack/react-router'
import { toast } from 'sonner'
import { useAuthStore } from '@/stores/auth-store'
import { ApiError } from '@/lib/api'
import { handleServerError } from '@/lib/handle-server-error'
import { shouldNotifyQueryError } from '@/lib/query-error-policy'
import { resetPanelQuerySession } from '@/lib/query-session'
import { setPanelChallenge, ssoInput } from '@/lib/sub2api-sso'
import { onPanelSessionChanged, onPanelSessionExpired, setSession } from '@/lib/session'
import { TooltipProvider } from '@/components/ui/tooltip'
import { DirectionProvider } from './context/direction-provider'
import { FontProvider } from './context/font-provider'
import { ThemeProvider } from './context/theme-provider'
import { routeTree } from './routeTree.gen'
import './styles/index.css'

onPanelSessionChanged(() => {
  void resetPanelQuerySession(queryClient)
})

onPanelSessionExpired(() => {
  useAuthStore.setState({ token: '', user: '', me: null })
  void resetPanelQuerySession(queryClient)
  toast.error('登录已过期')
  if (!window.location.hash.startsWith('#/login')) {
    window.location.hash = '/login'
  }
})

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: (failureCount, error) => {
        if (
          error instanceof ApiError &&
          (error.status === 401 || error.status === 403)
        ) {
          return false
        }
        return failureCount < 1
      },
      refetchOnWindowFocus: false,
      // panel data is dashboard-grade, not live — remounting a page within
      // this window should read cache instead of re-hitting the gateway
      staleTime: 30_000,
    },
  },
  queryCache: new QueryCache({
    onError: (error, query) => {
      if (!shouldNotifyQueryError(error, query)) return
      handleServerError(error)
    },
  }),
})

const router = createRouter({
  routeTree,
  history: createHashHistory(),
  context: { queryClient },
  defaultPreload: 'intent',
  defaultPreloadStaleTime: 0,
})

declare module '@tanstack/react-router' {
  interface Register {
    router: typeof router
  }
}

async function bootstrapSub2apiSso(): Promise<void> {
  try {
    const { token, theme, clean, endpoint } = ssoInput(window.location.href)
    if (theme === 'light' || theme === 'dark') {
      document.cookie = `vite-ui-theme=${theme}; path=/; max-age=31536000; SameSite=Lax`
    }
    if (!token) return
    window.history.replaceState(window.history.state, '', clean)
    const ctrl = new AbortController()
    const timer = window.setTimeout(() => ctrl.abort(), 6500)
    try {
      const resp = await fetch(endpoint, {
        credentials: 'same-origin',
        redirect: 'error',
        cache: 'no-store',
        referrerPolicy: 'no-referrer',
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token }),
        signal: ctrl.signal,
      })
      if (resp.status === 401) {
        const data = await resp.json()
        if (data.totp_required && typeof data.challenge === 'string') {
          setPanelChallenge(data.challenge)
          window.location.hash = '#/login'
        }
      } else if (resp.ok) {
        const data = (await resp.json()) as {
          ok?: boolean
          token?: string
          user?: string
        }
        if (data.ok && data.token) {
          const user = data.user || 'admin'
          setSession(data.token, user)
          useAuthStore.setState({ token: data.token, user, me: null })
          if (window.location.hash.startsWith('#/login')) {
            window.location.hash = '#/'
          }
        }
      }
    } finally {
      window.clearTimeout(timer)
    }
  } catch {
    // Non-fatal: fall back to normal login screen.
  }
}

const rootElement = document.getElementById('root')!
if (!rootElement.innerHTML) {
  void bootstrapSub2apiSso().finally(() => {
    const root = ReactDOM.createRoot(rootElement)
    root.render(
      <StrictMode>
        <QueryClientProvider client={queryClient}>
          <ThemeProvider defaultTheme='dark'>
            <FontProvider>
              <DirectionProvider>
                <TooltipProvider delayDuration={0}>
                  <RouterProvider router={router} />
                </TooltipProvider>
              </DirectionProvider>
            </FontProvider>
          </ThemeProvider>
        </QueryClientProvider>
      </StrictMode>
    )
  })
}
