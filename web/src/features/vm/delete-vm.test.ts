import { QueryClient, QueryObserver } from '@tanstack/react-query'
import type { ClusterApiNode } from '@/types/panel-cluster'
import { toast } from 'sonner'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import {
  completeGeminiDeletion,
  completeVmDeletion,
  nodeGoneOf,
  vmDeletePath,
} from './delete-vm'

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), warning: vi.fn() },
}))

let client: QueryClient

beforeEach(() => {
  vi.clearAllMocks()
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
})

afterEach(() => client.clear())

it('warns on legacy pending cleanup and awaits VM inventory', async () => {
  const key = ['panel', 'vms']
  const before = { count: 2 }
  const after = { count: 1 }
  client.setQueryData(key, before)
  let finish: (value: typeof after) => void = () => {}
  const observer = new QueryObserver(client, {
    queryKey: key,
    staleTime: Infinity,
    queryFn: () =>
      new Promise<typeof after>((resolve) => {
        finish = resolve
      }),
  })
  const unsubscribe = observer.subscribe(() => {})
  try {
    let completed = false
    const deletion = completeVmDeletion(
      client,
      { deleted: 'slot-a', reclaim_pending: true },
      '已切换活跃到 slot-b 并删除 slot-a'
    ).then(() => {
      completed = true
    })
    expect(toast.warning).toHaveBeenCalledExactlyOnceWith(
      '已切换活跃到 slot-b 并删除 slot-a',
      { description: '旧版本的资源回收尚未确认，请检查删除结果。' }
    )
    expect(toast.success).not.toHaveBeenCalled()
    await Promise.resolve()
    expect(completed).toBe(false)
    expect(client.getQueryData(key)).toEqual(before)
    finish(after)
    await deletion
    expect(client.getQueryData(key)).toEqual(after)
  } finally {
    unsubscribe()
  }
})

it('invalidates VM and dashboard counts after a confirmed deletion', async () => {
  const affected = [
    ['panel', 'vms'],
    ['panel', 'dashboard'],
  ]
  for (const key of [...affected, ['unrelated']]) client.setQueryData(key, {})
  await completeVmDeletion(client, { deleted: 'slot-a' })
  expect(toast.success).toHaveBeenCalledExactlyOnceWith('已删除')
  expect(toast.warning).not.toHaveBeenCalled()
  for (const key of affected)
    expect(client.getQueryState(key)?.isInvalidated).toBe(true)
  expect(client.getQueryState(['unrelated'])?.isInvalidated).toBe(false)
})

it('warns that a force delete left the node container in place', async () => {
  await completeVmDeletion(client, {
    deleted: 'slot-a',
    remote_teardown: 'skipped',
  })
  expect(toast.warning).toHaveBeenCalledExactlyOnceWith('已删除', {
    description: '节点不可达，节点上的容器没有清理。',
  })
  expect(toast.success).not.toHaveBeenCalled()
})

it('offers force delete only for a slot whose node is missing or offline', () => {
  const node = (
    state: ClusterApiNode['link']['state'],
    direct: 'ok' | 'down' | null = null
  ) =>
    ({
      id: 'node-a',
      link: { state },
      direct_link: direct ? { state: direct } : null,
    }) as ClusterApiNode
  expect(nodeGoneOf({ node_id: null }, [])).toBeNull()
  expect(nodeGoneOf({ node_id: 'node-a' }, undefined)).toBeNull()
  expect(nodeGoneOf({ node_id: 'node-a' }, [])).toBe('missing')
  expect(nodeGoneOf({ node_id: 'node-a' }, [node('ready')])).toBeNull()
  expect(nodeGoneOf({ node_id: 'node-a' }, [node('backoff')])).toBe('offline')
  expect(nodeGoneOf({ node_id: 'node-a' }, [node('error', 'down')])).toBe(
    'offline'
  )
  expect(nodeGoneOf({ node_id: 'node-a' }, [node('backoff', 'ok')])).toBeNull()
  expect(vmDeletePath('slot a')).toBe('/api/panel/vms/slot%20a')
  expect(vmDeletePath('slot-a', true)).toBe('/api/panel/vms/slot-a?force=1')
})

it('retains legacy cleanup warnings without contacting any license service', async () => {
  const geminiKey = ['panel', 'gemini-environments']
  const subKey = ['panel', 'retired']
  client.setQueryData(geminiKey, {})
  client.setQueryData(subKey, {})
  client.setQueryData(['unrelated'], {})

  await completeGeminiDeletion(client, { reclaim_pending: true }, 'gem-01')
  expect(toast.warning).toHaveBeenCalledExactlyOnceWith('已删除 gem-01', {
    description: '旧版本的资源回收尚未确认，请检查删除结果。',
  })
  expect(toast.success).not.toHaveBeenCalled()
  expect(client.getQueryState(geminiKey)?.isInvalidated).toBe(true)
  expect(client.getQueryState(subKey)?.isInvalidated).toBe(false)
  expect(client.getQueryState(['unrelated'])?.isInvalidated).toBe(false)
})

it('shows success toast when Gemini deletion completes without pending reclaim', async () => {
  const geminiKey = ['panel', 'gemini-environments']
  client.setQueryData(geminiKey, {})

  await completeGeminiDeletion(client, {}, 'gem-02')
  expect(toast.success).toHaveBeenCalledExactlyOnceWith('已删除 gem-02')
  expect(toast.warning).not.toHaveBeenCalled()
  expect(client.getQueryState(geminiKey)?.isInvalidated).toBe(true)
})
