import type { ElementType } from 'react'
import type * as JsxDevRuntime from 'react/jsx-dev-runtime'
import type * as JsxRuntime from 'react/jsx-runtime'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { VmPackageImportCard } from './vm-package-card'

/** 以合成包触发实际回调，核对 UI 拒绝和提交到面板的请求体。 */
const ui = vi.hoisted(() => ({
  active: false,
  values: [] as unknown[],
  cursor: 0,
  nodes: [] as Array<{ type: unknown; props: Record<string, unknown> }>,
}))

function capture<Rest extends unknown[], Result>(
  jsx: (type: ElementType, props: unknown, ...rest: Rest) => Result
) {
  return (type: ElementType, props: unknown, ...rest: Rest) => {
    if (ui.active && props && typeof props === 'object')
      ui.nodes.push({ type, props: props as Record<string, unknown> })
    return jsx(type, props, ...rest)
  }
}

vi.mock('react/jsx-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof JsxRuntime>()
  return { ...actual, jsx: capture(actual.jsx), jsxs: capture(actual.jsxs) }
})
vi.mock('react/jsx-dev-runtime', async (importOriginal) => {
  const actual = await importOriginal<typeof JsxDevRuntime>()
  return { ...actual, jsxDEV: capture(actual.jsxDEV) }
})
vi.mock('react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react')>()
  return {
    ...actual,
    useState: (initial: unknown) => {
      if (!ui.active) return actual.useState(initial)
      const idx = ui.cursor++
      if (idx >= ui.values.length)
        ui.values[idx] =
          typeof initial === 'function' ? (initial as () => unknown)() : initial
      return [
        ui.values[idx],
        (next: unknown) => {
          ui.values[idx] =
            typeof next === 'function'
              ? (next as (prev: unknown) => unknown)(ui.values[idx])
              : next
        },
      ]
    },
  }
})

const apiMock = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', async (orig) => ({
  ...(await orig<typeof import('@/lib/api')>()),
  api: apiMock,
}))

let qc: QueryClient
function render() {
  ui.cursor = 0
  ui.nodes = []
  return renderToStaticMarkup(
    <QueryClientProvider client={qc}>
      <VmPackageImportCard />
    </QueryClientProvider>
  )
}
function textOf(children: unknown): string {
  if (children == null || typeof children === 'boolean') return ''
  if (Array.isArray(children)) return children.map(textOf).join('')
  if (typeof children === 'object')
    return textOf(
      (children as { props?: { children?: unknown } }).props?.children
    )
  return String(children)
}
function find(pred: (p: Record<string, unknown>) => boolean) {
  const hit = ui.nodes.find((n) => pred(n.props))
  if (!hit) throw new Error('element not found')
  return hit.props
}
const osPicker = (p: Record<string, unknown>) =>
  p.label === '导入包模拟计算机系统' && typeof p.onChange === 'function'
const createButton = (p: Record<string, unknown>) =>
  typeof p.onClick === 'function' &&
  /创建槽位|导入并创建/.test(textOf(p.children))

function paste(doc: unknown) {
  render()
  const textarea = find(
    (p) => p.placeholder === '把 vm2api-vm-package 贴在这里'
  )
  ;(textarea.onChange as (e: unknown) => void)({
    target: { value: JSON.stringify(doc) },
  })
  return render()
}
async function submitted() {
  ;(find(createButton).onClick as () => void)()
  await vi.waitFor(() => expect(apiMock).toHaveBeenCalledTimes(1))
  const [url, init] = apiMock.mock.calls[0] as [
    string,
    { method: string; body: string },
  ]
  expect(url).toBe('/api/panel/vms/package')
  expect(init.method).toBe('POST')
  return JSON.parse(init.body)
}

const claudePkg = (vm: Record<string, unknown> = {}, extra = {}) => ({
  type: 'vm2api-vm-package',
  version: 2,
  vm: { platform: 'anthropic', ...vm },
  ...extra,
})

beforeEach(() => {
  apiMock.mockReset()
  apiMock.mockResolvedValue({ vm: { id: 'gpt-slot-24' } })
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  ui.active = true
  ui.values = []
})
afterEach(() => {
  ui.active = false
})

describe('本机 Docker 账号包导入', () => {
  it('明确拒绝已退役的平台，手动触发回调也不会提交', () => {
    const html = paste(claudePkg())
    expect(html).toContain('此版本不支持该平台')
    expect(html).not.toContain('模拟计算机系统')
    expect(find(createButton).disabled).toBe(true)
    ;(find(createButton).onClick as () => void)()
    expect(apiMock).not.toHaveBeenCalled()
  })

  it.each(['host', 'kvm'])('将旧 %s 包的所有运行形态统一转为 Docker', async (type) => {
    const doc = {
      type: 'vm2api-vm-package', version: 2, runtime_type: type,
      vm: { platform: 'openai', runtime_type: type, runtime: { type, container: 'old' } },
      environment: { runtime_type: type, runtime: { type } },
    }
    const html = paste(doc)
    expect(html).toContain('统一改为 Docker')
    const body = await submitted()
    for (const v of [body, body.vm, body.environment]) expect(v.runtime_type).toBe('docker')
    expect(body.vm.runtime).toEqual({ type: 'docker' })
    expect(body.environment.runtime).toEqual({ type: 'docker' })
  })

  it('多账号包被拦截，更换为单账号包后恢复提交', async () => {
    const doc = {
      type: 'vm2api-vm-package', version: 2, vm: { platform: 'openai' },
      credential: { platform: 'openai', accounts: [{ access_token: 'one' }, { access_token: 'two' }] },
    }
    expect(paste(doc)).toContain('每个容器限一个账号')
    expect(find(createButton).disabled).toBe(true)
    ;(find(createButton).onClick as () => void)()
    expect(apiMock).not.toHaveBeenCalled()
    doc.credential.accounts.pop()
    expect(paste(doc)).not.toContain('每个容器限一个账号')
    expect(find(createButton).disabled).toBe(false)
    expect((await submitted()).credential).toEqual(doc.credential)
  })

  it('无运行形态的 GPT 包默认采用 Docker', async () => {
    const doc = {
      type: 'vm2api-vm-package',
      version: 1,
      vm: { id: 'vm-c-01', platform: 'openai', family: 'codex' },
      credential: { platform: 'openai', accounts: [{ access_token: 'one' }] },
    }
    const html = paste(doc)
    expect(html).not.toContain('导入包模拟计算机系统')
    expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
    const body = await submitted()
    expect(body.runtime_type).toBe('docker')
    expect('computer_os' in body.vm).toBe(false)
  })

  it('Gemini 包走单独的环境导入，不会被改成 Codex 包', async () => {
    const doc = { type: 'vm2api-vm-package', version: 2, vm: { platform: 'gemini' } }
    expect(paste(doc)).toContain('导入并创建 Gemini 环境')
    expect(await submitted()).toEqual(doc)
  })

  it('校验失败：非法 JSON 不发请求', () => {
    render()
    ;(
      find((p) => p.placeholder === '把 vm2api-vm-package 贴在这里')
        .onChange as (e: unknown) => void
    )({ target: { value: '{"type": "vm2api-vm-package",' } })
    const html = render()
    expect(html).toContain('JSON 还不是一份完整的包')
    expect(ui.nodes.some((n) => osPicker(n.props))).toBe(false)
    ;(find(createButton).onClick as () => void)()
    render()
    expect(apiMock).not.toHaveBeenCalled()
  })
})
