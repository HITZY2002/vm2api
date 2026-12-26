import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { Tabs } from '@/components/ui/tabs'
import { CodexKernelHealthFields } from './codex-kernel-health-card'
import {
  CreateVmForm,
  draftSpecRows,
} from './create-vm-form'
import { VmOpsTab } from './detail-ops-tab'
import { VmPhysicalFeaturesCard } from './physical-features-card'
import { RuntimeChip } from './runtime-chip'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children }: { children: React.ReactNode }) => children,
}))

const draft = {
  name: '测试槽',
  setName: () => {},
  platform: 'openai',
  kernel: 'ubuntu-24.04',
  setKernel: () => {},
  runtimeType: 'docker',
  memory: '1g',
  setMemory: () => {},
  region: 'auto',
  setRegion: () => {},
  locale: 'en_US.UTF-8',
  setLocale: () => {},
  typedName: '测试槽',
  create: { isPending: false, mutate: () => {} },
  blocked: false,
  pinnedAfter: true,
}

describe('slot name wording', () => {
  it('requires a local Docker App Server and keeps retired runtime choices hidden', () => {
    const html = renderToStaticMarkup(<CreateVmForm draft={draft as never} variant='flow' />)
    expect(html).toContain('官方 Codex App Server')
    expect(html).toContain('本机 Docker')
    expect(html).not.toMatch(/CRAG|cli-node|KVM|宿主机服务/)
  })
  it('keeps the display-name explanation visible', () => {
    const html = renderToStaticMarkup(
      <CreateVmForm draft={draft as never} variant='dialog' />
    )
    expect(html).toContain('aria-describedby="slot-name-help"')
    expect(html).toContain('名称只用于显示。系统自动分配固定账号编号')
    expect(html).toContain('并发跟随设置里的全局默认')
  })

  it('hides the exit selector for non-admin users in the create dialog', () => {
    const exitDraft = {
      ...draft,
      pinnedAfter: false,
      after: 'proxy',
      setAfter: () => {},
      wantsExit: true,
      exit: {
        visible: false,
        value: '__auto__',
        setValue: () => {},
        options: [],
        poolLimit: 5,
        labelOpts: { revealNode: false },
        proxyId: null,
      },
    }
    const userHtml = renderToStaticMarkup(
      <CreateVmForm
        draft={{ ...exitDraft, isAdmin: false } as never}
        variant='dialog'
      />
    )
    expect(userHtml).not.toContain('aria-label="出口"')

    const adminHtml = renderToStaticMarkup(
      <CreateVmForm
        draft={
          {
            ...exitDraft,
            isAdmin: true,
            exit: { ...exitDraft.exit, visible: true },
          } as never
        }
        variant='dialog'
      />
    )
    expect(adminHtml).toContain('aria-label="出口"')
  })

  it('shows the actual container and browser lifecycle in the receipt', () => {
    const rows = draftSpecRows(draft as never)
    expect(rows.find((r) => r.label === '形态')?.value).toBe('本机 Docker · 独立容器')
    expect(rows.find((r) => r.label === '浏览器')?.value).toBe('按需启动')
    expect(rows.find((r) => r.label === '系统')?.value).toBe('Ubuntu 24.04')
  })
})

describe('Codex Docker runtime UI', () => {
  it('renders RuntimeChip for host, docker, and kvm', () => {
    expect(
      renderToStaticMarkup(<RuntimeChip vm={{ runtime_type: 'host' }} />)
    ).toContain('宿主机 Rust 内核')
    expect(
      renderToStaticMarkup(<RuntimeChip vm={{ runtime: { type: 'host' } }} />)
    ).toContain('宿主机 Rust 内核')
    expect(
      renderToStaticMarkup(<RuntimeChip vm={{ runtime_type: 'kvm' }} />)
    ).toContain('KVM')
    expect(renderToStaticMarkup(<RuntimeChip vm={{}} />)).toContain('容器')
  })

  it('renders CodexKernelHealthFields for both ABI 2 shared mode and legacy ABI 1', () => {
    const sharedHtml = renderToStaticMarkup(
      <CodexKernelHealthFields
        health={{
          reachable: true,
          mode: 'shared',
          abi: 2,
          registry_state: 'ready',
          worker_version: '0.5.0',
          proxy_ok: true,
          accounts: { total: 6, ready: 5, failing: 1 },
        }}
      />
    )
    expect(sharedHtml).toContain('共享守护 (ABI 2) · 已就绪')
    expect(sharedHtml).toContain('0.5.0')
    expect(sharedHtml).toContain('托管账号')
    expect(sharedHtml).toContain('共 6 · 就绪 5 · 异常 1')

    const legacyHtml = renderToStaticMarkup(
      <CodexKernelHealthFields
        health={{
          reachable: true,
          worker_version: '0.4.10',
          proxy_ok: true,
          accounts: 1,
        }}
      />
    )
    expect(legacyHtml).toContain('0.4.10')
    expect(legacyHtml).toContain('凭证条数')
    expect(legacyHtml).not.toContain('运行模式')
  })

  it('renders computer_profile and reset button on Codex VmPhysicalFeaturesCard without collect button', () => {
    const codexVm = {
      id: 'vm-c-01',
      name: 'Codex Host 01',
      platform: 'openai',
      family: 'codex',
      runtime_type: 'host' as const,
      computer_profile: {
        provider: 'codex',
        platform: 'linux',
        fingerprint_rev: 2,
        egress: {
          bound_ip: '198.51.100.10',
          request_ip_address: '203.0.113.42',
          geo: {
            country: 'United States',
            iso3166: 'US',
            region: 'Oregon',
            city: 'Portland',
            timezone: 'America/Los_Angeles',
            locale: 'en-US',
            source: 'proxy_geo',
          },
        },
        device: {
          hostname: 'wks-codex-01',
          mac_address: '00:1b:21:86:b5:94',
          machine_id: 'ce7f6831cfb9c49da065bb5064e3428f',
          installation_id: '11111111-2222-4333-8444-555555555555',
          os_id: 'ubuntu',
          os_version: '24.04',
          os_release: { id: 'ubuntu', version_id: '24.04' },
          machine: 'x86_64',
          term: 'xterm-256color',
          timezone: 'America/Los_Angeles',
          locale: 'en-US',
        },
      },
    }
    const html = renderToStaticMarkup(
      <VmPhysicalFeaturesCard
        vm={codexVm}
        onCollect={() => {}}
        onResetFingerprint={() => {}}
      />
    )
    expect(html).toContain('Linux · x86_64 · v2')
    expect(html).toContain('ubuntu 24.04')
    expect(html).toContain('wks-codex-01')
    expect(html).toContain('203.0.113.42')
    expect(html).toContain('Portland, Oregon · US')
    expect(html).toContain('实测')
    expect(html).toContain('重置硬件指纹')
    expect(html).not.toContain('>采集<')

    const claudeHtml = renderToStaticMarkup(
      <VmPhysicalFeaturesCard
        vm={{ id: 'vm-a-01', platform: 'anthropic', runtime_type: 'docker' }}
        onCollect={() => {}}
      />
    )
    expect(claudeHtml).toContain('>采集<')
    expect(claudeHtml).not.toContain('重置硬件指纹')
  })

  it('keeps Docker isolation and never offers host migration', () => {
    const baseProps = {
      proxy: {},
      savingTimezone: false,
      onAction: () => {},
      busy: () => false,
      onRefresh: () => {},
      onTimezoneSave: () => {},
      onTimezoneFollowProxy: () => {},
      onReset: () => {},
      onDelete: () => {},
    }

    const renderOps = (vm: Parameters<typeof VmOpsTab>[0]['vm']) => {
      const qc = new QueryClient()
      return renderToStaticMarkup(
        <QueryClientProvider client={qc}>
          <Tabs defaultValue='ops'>
            <VmOpsTab {...baseProps} vm={vm} />
          </Tabs>
        </QueryClientProvider>
      )
    }

    const hostHtml = renderOps({
      id: 'vm-c-01',
      platform: 'openai',
      family: 'codex',
      runtime_type: 'host',
      runtime: { type: 'host' },
    })
    expect(hostHtml).toContain('宿主机运行形态')
    expect(hostHtml).toContain('宿主机 Rust 内核')
    expect(hostHtml).not.toContain('迁移至宿主机并清理空壳容器')
    expect(hostHtml).not.toContain('采集特征')

    const legacyHtml = renderOps({
      id: 'vm-c-02',
      platform: 'openai',
      family: 'codex',
      runtime_type: 'docker',
      runtime: { type: 'docker', container: 'kin-vm-c-02' },
    })
    expect(legacyHtml).not.toContain('迁移至宿主机并清理空壳容器')
    expect(legacyHtml).toContain('重载 Codex 服务')
    expect(legacyHtml).toContain('kin-vm-c-02')
    expect(legacyHtml).not.toContain('>采集特征<')
    expect(legacyHtml).not.toContain('>刷新凭证<')
    expect(legacyHtml).not.toContain('>执行官方初装<')

    const claudeOpsHtml = renderOps({
      id: 'vm-a-01',
      platform: 'anthropic',
      runtime_type: 'docker',
    })
    expect(claudeOpsHtml).toContain('对齐官方指纹')
    expect(claudeOpsHtml).not.toContain('>采集特征<')
    expect(claudeOpsHtml).not.toContain('>刷新凭证<')
    expect(claudeOpsHtml).not.toContain('>执行官方初装<')
  })

  it('blocks the remote-node shortcut instead of accidentally creating a local slot', () => {
    const html = renderToStaticMarkup(
      <CreateVmForm draft={{ ...draft, blocked: true } as never} variant='dialog' />
    )
    expect(html).toContain('当前选择了远端节点')
    expect(html).toMatch(/<button\b(?=[^>]*\btype="submit")(?=[^>]*\bdisabled)[^>]*>/)
  })
})
