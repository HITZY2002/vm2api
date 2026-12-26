import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { meQueryOptions } from '@/features/auth/queries'
import { routingQueryOptions } from '@/features/settings/queries'
import { resolveCreateVmDefaults } from '@/features/vm/create-vm-form'
import { normalizeVmConfig } from '@/features/vm/machine-spec'
import { vmCreateOptionsQueryOptions } from '@/features/vm/queries'
import { SpecsPage } from './index'

describe('resolveCreateVmDefaults (Create & Import prefill)', () => {
  it('ignores old runtime options without losing supported preferences', () => {
    const vmCfg = normalizeVmConfig({
      default_platform: 'anthropic', default_dataplane: 'crag',
      default_runtime: 'kvm', default_kernel: 'crag-debian13',
      default_region: 'us-west', default_locale: 'zh_CN.UTF-8', memory: '2g',
    })
    const input = { vmCfg, kernelOverride: null, regionOverride: null, localeOverride: null }
    expect(resolveCreateVmDefaults(input)).toEqual({
      platform: 'openai', runtimeType: 'docker', kernel: 'debian-12',
      region: 'us-west', locale: 'zh_CN.UTF-8',
    })
    expect(vmCfg.memory).toBe('2g')
    expect(resolveCreateVmDefaults({ ...input, kernelOverride: 'ubuntu-24.04', localeOverride: 'en_US.UTF-8' }))
      .toMatchObject({ kernel: 'ubuntu-24.04', locale: 'en_US.UTF-8', region: 'us-west' })
    expect(resolveCreateVmDefaults({ ...input, kernelOverride: 'debian-13' }).kernel).toBe('debian-12')
  })
})
describe('SpecsPage slot defaults UI', () => {
  it('renders platform/dataplane, system/environment groups and right-rail summary', () => {
    const qc = new QueryClient()
    // The global defaults form is the admin view of /specs.
    qc.setQueryData(meQueryOptions().queryKey, { user: 'admin', role: 'admin' })
    qc.setQueryData(routingQueryOptions().queryKey, {
      vm: {
        default_platform: 'anthropic',
        default_dataplane: 'crag',
        default_runtime: 'kvm',
        default_kernel: 'debian-12',
        default_region: 'us-west',
        default_locale: 'zh_CN.UTF-8',
        memory: '2g',
        vcpus: 2,
        disk_gb: 1,
      },
    })
    qc.setQueryData(vmCreateOptionsQueryOptions().queryKey, {
      vm: {},
      kvm: { ok: true, accel: 'kvm', error: null },
      crag_supported: true,
    })
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <SpecsPage />
      </QueryClientProvider>
    )
    expect(html).toContain('官方 Codex App Server')
    expect(html).toContain('本机 Docker')
    expect(html).toContain('默认系统与环境')
    expect(html).toContain('Debian 12 · 美西 · zh_CN')
    expect(html).not.toMatch(/CRAG|KVM|宿主机服务|模拟计算机/)
    expect(html).toContain('新建 / 导入默认预选')
    expect(html).toContain('中文 (zh_CN)')
    expect(html).toContain('2 GB')
  })
})
