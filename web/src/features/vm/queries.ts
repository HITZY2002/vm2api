import { keepPreviousData, queryOptions } from '@tanstack/react-query'
import type {
  OfficialCcBootstrapPayload,
  TestModelsPayload,
  VmCreateOptions,
  VmCredentialResponse,
  VmDetailPayload,
  VmSeedSettings,
  VmsListResponse,
} from '@/types/panel-vm'
import { api } from '@/lib/api'
import { type ReadState, untilNextPoll } from '@/lib/query-poll'

/** 创建表单默认规格 + 本机 KVM 能力。ACL 与 POST /vms/create 相同，租户可读。 */
export function vmCreateOptionsQueryOptions() {
  return queryOptions({
    queryKey: ['panel', 'vms', 'create-options'] as const,
    queryFn: () => api<VmCreateOptions>('/api/panel/vms/create-options'),
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    retry: false,
  })
}

export function vmsListQueryOptions(refetchInterval?: number) {
  return queryOptions({
    queryKey: ['panel', 'vms'] as const,
    queryFn: async ({ signal }) => {
      const data = await api<VmsListResponse>('/api/panel/vms', { signal })
      return {
        items: data.items || [],
        pool_queue: data.pool_queue,
        main_pools: data.main_pools,
        viewer_usage: data.viewer_usage ?? null,
      }
    },
    ...(refetchInterval
      ? {
          refetchInterval: ({ state }: { state: ReadState }) =>
            untilNextPoll(state, refetchInterval),
          refetchOnWindowFocus: false,
        }
      : {}),
  })
}

export function vmQueryOptions(id: string) {
  return queryOptions({
    queryKey: ['panel', 'vm', id] as const,
    queryFn: () =>
      api<VmDetailPayload>(`/api/panel/vms/${encodeURIComponent(id)}`),
  })
}

export function vmSeedQueryOptions(id: string) {
  return queryOptions({
    queryKey: ['panel', 'vm', id, 'seed'] as const,
    queryFn: () =>
      api<VmSeedSettings>(
        `/api/panel/vms/${encodeURIComponent(id)}/seed-settings`
      ),
    refetchInterval: false,
  })
}

/** Upload audit lines only — does not share the seed form query key. */
export function vmSeedUploadLogQueryOptions(id: string) {
  return queryOptions({
    queryKey: ['panel', 'vm', id, 'seed-upload-log'] as const,
    queryFn: async () => {
      const data = await api<VmSeedSettings>(
        `/api/panel/vms/${encodeURIComponent(id)}/seed-settings?debug=1`
      )
      if (data.telemetry_log_error) {
        throw new Error('所在 VM 的原生计数记录暂不可读取')
      }
      const lines = data.telemetry_log
      return Array.isArray(lines)
        ? lines.filter(
            (line): line is string => typeof line === 'string' && line !== ''
          )
        : []
    },
    refetchInterval: false,
  })
}

export function vmCredentialQueryOptions(id: string, enabled = true) {
  return queryOptions({
    queryKey: ['panel', 'vm', id, 'credential'] as const,
    queryFn: () =>
      api<VmCredentialResponse>(
        `/api/panel/vms/${encodeURIComponent(id)}/oauth/credential`
      ),
    enabled,
    gcTime: 0,
    staleTime: 0,
  })
}

export function testModelsQueryOptions(vmId: string) {
  return queryOptions({
    queryKey: ['panel', 'test-models', vmId || ''] as const,
    queryFn: () => {
      const q = vmId ? `?vm_id=${encodeURIComponent(vmId)}` : ''
      return api<TestModelsPayload>(`/api/panel/test-models${q}`)
    },
    enabled: !!vmId,
  })
}

export function officialCcBootstrapQueryOptions(id: string, enabled = true) {
  return queryOptions({
    queryKey: ['panel', 'vm', id, 'official-cc'] as const,
    queryFn: ({ signal }) =>
      api<OfficialCcBootstrapPayload>(
        `/api/panel/vms/${encodeURIComponent(id)}/official-cc-bootstrap`,
        { signal }
      ),
    enabled,
    refetchInterval: (query) =>
      query.state.data?.status?.status === 'running' ? 2500 : false,
  })
}

export type VmHealthRange = '24h' | '7d'

export type VmHealthPayload = {
  range: VmHealthRange
  slot_min: number
  start: string
  buckets: Array<[number, number]> | null
  top_errors: Array<{
    code: string
    status: number | null
    count: number
    last_at: string
  }>
}

/** 展开明细的请求健康：按需取，30 秒内复用。 */
export function vmHealthQueryOptions(
  id: string,
  range: VmHealthRange,
  isGemini = false
) {
  return queryOptions({
    queryKey: [
      'panel',
      isGemini ? 'gemini' : 'vm',
      id,
      'health',
      range,
    ] as const,
    queryFn: () =>
      api<VmHealthPayload>(
        isGemini
          ? `/api/panel/gemini/environments/${encodeURIComponent(id)}/health?range=${range}`
          : `/api/panel/vms/${encodeURIComponent(id)}/health?range=${range}`
      ),
    placeholderData: keepPreviousData,
    staleTime: 30_000,
  })
}

export function vmStatsDetailQueryOptions(id: string, isGemini = false) {
  return queryOptions({
    queryKey: ['panel', isGemini ? 'gemini-stats' : 'vm', id] as const,
    queryFn: () =>
      api<VmDetailPayload>(
        isGemini
          ? `/api/panel/gemini/environments/${encodeURIComponent(id)}/stats`
          : `/api/panel/vms/${encodeURIComponent(id)}`
      ),
  })
}
