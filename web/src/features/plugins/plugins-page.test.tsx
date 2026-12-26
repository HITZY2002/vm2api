import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { PluginDetail, PluginSlotState } from '@/types/panel-plugins'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'
import { TooltipProvider } from '@/components/ui/tooltip'
import { DubiasFingerprintPanel } from './dubias-panel'
import { PluginsPage } from './index'

vi.mock('@tanstack/react-router', () => ({
  Link: ({ children }: { children?: React.ReactNode }) => <a>{children}</a>,
}))

function slot(over: Partial<PluginSlotState>): PluginSlotState {
  return {
    vm_id: 'vm',
    email: null,
    vm_status: 'running',
    schedulable: true,
    proxy_id: null,
    proxy_host: null,
    proxy_port: null,
    proxy_label: null,
    schedule_level: null,
    plan_type: null,
    status: 'unknown',
    consecutive_degraded: 0,
    last_probe_at: null,
    last_probe_result: null,
    last_probe_detail: null,
    last_error: null,
    last_error_at: null,
    last_model: null,
    last_action: null,
    tried_proxies: [],
    switches: [],
    updated_at: null,
    degraded_threshold: 3,
    ...over,
    vm_name: over.vm_name ?? over.vm_id ?? 'vm',
  }
}

const cfg = {
  interval_sec: 900,
  model: 'gpt-6.3-astra',
  degraded_threshold: 3,
  max_busy_retries: 2,
  auto_switch_proxy: false,
  passive_detect_enabled: true,
  restrict_on_degraded: true,
  timeout_ms: 30_000,
  concurrency: 4,
}

const at = new Date().toISOString()
const slots = [
  slot({
    vm_id: 'vm-ok',
    status: 'normal',
    detection_source: 'manual_pelican',
    last_probe_result: 'normal',
    last_probe_at: at,
    scheduled_eligible: true,
  }),
  slot({
    vm_id: 'vm-deg',
    status: 'degraded',
    detection_source: 'audio_probe',
    last_probe_result: 'degraded',
    last_probe_at: at,
    last_model: cfg.model,
    last_signals: { audio_check: { at, model: cfg.model, result: 'degraded' } },
    consecutive_degraded: 2,
    scheduled_eligible: true,
  }),
  // Restricted + degraded 3/3 with image key explicitly usable.
  slot({
    vm_id: 'vm-res-deg',
    detection_source: 'audio_probe',
    last_probe_detail: '200/SSE_FAIL (2482ms)',
    status: 'degraded',
    consecutive_degraded: 3,
    restricted: true,
    image_key_available: true,
    scheduled_eligible: false,
    manual_hold: true,
  }),
  // Restricted + probed normal + count cleared (proxy swapped), image key field missing.
  slot({
    vm_id: 'vm-res-zero',
    status: 'normal',
    consecutive_degraded: 0,
    restricted: true,
    scheduled_eligible: true,
    automatic_rest: true,
    restricted_reason: 'openai_quality_rest',
    last_signals: { quality: { confirmations: 1 } },
    next_scheduled_probe_at: '2099-01-01T00:00:00.000Z',
  }),
  slot({ vm_id: 'vm-new', scheduled_eligible: true }),
]

const detail: PluginDetail = {
  id: 'openai-degraded',
  review_mode: 'on_demand',
  review_budget: {
    limit: 6,
    used: 2,
    remaining: 4,
    window_hours: 24,
    max_requests: 3,
    manual_max_requests: 2,
    auto_method: 'dubias-v1',
    min_confidence: 0.95,
    sample_minutes: 30,
    min_passes: 2,
    auto_slot_limit: 3,
  },
  name: 'OpenAI 降级检测',
  description: 'desc',
  version: '1.0.0',
  category: 'monitor',
  builtin: true,
  enabled: true,
  running: false,
  config: cfg,
  default_config: cfg,
  last_run_at: null,
  last_run_summary: null,
  updated_at: null,
  next_scheduled_run_at: '2099-01-01T00:00:00.000Z',
  scheduled_target_count: 4,
  // Backend counts by probe status only: restricted slots are also in normal/degraded.
  stats: {
    total_slots: 5,
    running_slots: 5,
    normal: 2,
    degraded: 2,
    unknown: 1,
    with_error: 0,
    restricted: 2,
  },
  slots,
  runs: [],
}

function renderPage(data: PluginDetail = detail) {
  const qc = new QueryClient()
  qc.setQueryData(['panel', 'vms'], {
    items: [
      {
        id: 'vm-ok',
        openai_degradation: {
          status: 'normal',
          consecutive_degraded: 0,
          native_observation: {
            state: 'ready',
            review_progress: {
              model: cfg.model,
              consecutive: 2,
              valid_until_ms: Date.now() + 100000,
            },
            latest: {
              at_ms: Date.now(),
              rerouted: true,
              from_model: 'model-a',
              to_model: 'model-b',
            },
          },
        },
      },
    ],
  })
  qc.setQueryData(['panel', 'plugins'], { plugins: [data] })
  qc.setQueryData(['panel', 'plugins', 'openai-degraded', 50], data)
  return renderToStaticMarkup(
    <QueryClientProvider client={qc}>
      <TooltipProvider>
        <PluginsPage />
      </TooltipProvider>
    </QueryClientProvider>
  )
}

/** Slice the desktop table (xl+) so card + table duplicates don't double-count. */
function tableOf(html: string): string {
  const at = html.indexOf('hidden overflow-x-auto xl:block')
  expect(at).toBeGreaterThan(0)
  return html.slice(at)
}

function cardsOf(html: string): string {
  const a = html.indexOf('data-slot="slot-cards"')
  const b = html.indexOf('hidden overflow-x-auto xl:block')
  expect(a).toBeGreaterThan(0)
  return html.slice(a, b)
}

function rowOf(section: string, vmId: string, attr: string): string {
  const parts = section.split(attr)
  const hit = parts.find((p) => p.includes(`>${vmId}<`))
  expect(hit, vmId).toBeDefined()
  return hit!
}

describe('/plugins openai-degraded panel (UI review round 2)', () => {
  it('keeps long slot labels separate from the link, status and email in both layouts', () => {
    const alias = 'production-' + '非常长的别名'.repeat(20)
    const email = 'account-' + 'q'.repeat(48) + '@example.test'
    const html = renderPage({
      ...detail,
      slots: [slot({ vm_id: 'vm-id', vm_name: alias, email })],
    })
    for (const section of [tableOf(html), cardsOf(html)]) {
      expect(section).toContain('data-slot-identity="vm-id"')
      expect(section).toContain('>vm-id</a>')
      expect(section).toMatch(/data-slot-runtime=""[^>]*>运行</)
      expect(section).toContain('title="' + alias + '">' + alias + '<')
      expect(section).toContain('title="' + email + '">' + email + '<')
    }
    expect(renderPage()).not.toContain('data-slot-alias=')
  })
  it('marks legacy generic probe errors and explains actual recovery semantics', () => {
    const html = renderPage()
    expect(html).toContain('连续 2 轮通过才恢复')
    expect(html).not.toContain('音频复测通过后自动恢复')
    expect(html.match(/旧记录只标明流失败/g)).toHaveLength(2)
  })
  it('shows restricted above degraded/normal and never a green normal for restricted slots (item 1)', () => {
    const table = tableOf(renderPage())
    const resZero = rowOf(table, 'vm-res-zero', 'data-slot-row=')
    expect(resZero).toContain('data-slot-degradation="restricted"')
    expect(resZero).not.toContain('data-slot-degradation="normal"')
    expect(resZero).not.toContain('status-ok')
    expect(resZero).toContain('恢复确认 1/2')
    expect(resZero).toContain('data-slot-schedule="next"')

    const resDeg = rowOf(table, 'vm-res-deg', 'data-slot-row=')
    expect(resDeg).toContain('data-slot-degradation="restricted"')
    expect(resDeg).not.toContain('data-slot-degradation="degraded"')
    expect(resDeg).toContain('仅手动恢复')
    expect(resDeg).toContain('data-slot-schedule="manual"')
  })

  it('keeps historical audio and live streaks separate in both layouts', () => {
    const html = renderPage()
    const table = tableOf(html)
    for (const [key, zh] of [
      ['restricted', '受限'],
      ['degraded', '音频拒绝'],
      ['normal', '人工通过'],
      // Review round 3, item 2: one name 「模型未探测」 on /plugins and /vm.
      ['unknown', '模型未探测'],
    ]) {
      expect(table).toMatch(
        new RegExp(
          `data-slot-degradation="${key}" title="${key}[^"]*"[^>]*>${zh}<`
        )
      )
    }
    expect(table).not.toMatch(/>(normal|degraded)</)
    expect(table).not.toMatch(/>未探测</)
    expect(html).toMatch(
      /data-slot-filter="unknown"[^>]*>待确认<span class="tabular-nums">1</
    )
    expect(table).toContain('连续异常 2/3')
    expect(cardsOf(html)).toContain('连续异常 2/3')
    expect(table).not.toContain('明确音频拒绝 3/3')
    expect(html).toContain('人工限制仅手动恢复')
    expect(html).not.toMatch(/>(normal|degraded)</)
  })

  it('counts 降级 the same way on the stat card and the filter tab (item 3)', () => {
    const html = renderPage()
    const stat = (k: string) =>
      html.match(new RegExp(`data-stat="${k}"[^>]*>(\\d+)<`))?.[1]
    const tab = (k: string) =>
      html.match(
        new RegExp(
          `data-slot-filter="${k}"[^>]*>[^<]*<span class="tabular-nums">(\\d+)<`
        )
      )?.[1]
    // Backend stats.degraded=2 (includes restricted); both the card and the tab exclude it.
    expect(stat('degraded')).toBe('1')
    expect(tab('degraded')).toBe('1')
    expect(stat('restricted')).toBe('2')
    expect(tab('restricted')).toBe('2')
    expect(stat('normal')).toBe('1')
    expect(tab('normal')).toBe('1')
    expect(stat('unknown')).toBe(tab('unknown'))
  })

  it('shows current native activity on both layouts only for the same slot', () => {
    const html = renderPage()
    expect(html).toContain('近 30 分钟有样本的槽位 1 / 5')
    for (const [markup, attr] of [
      [cardsOf(html), 'data-slot-card='],
      [tableOf(html), 'data-slot-row='],
    ] as const) {
      const current = rowOf(markup, 'vm-ok', attr)
      expect(current).toContain('已报告改派')
      expect(current).toContain('model-a → model-b')
      expect(rowOf(markup, 'vm-deg', attr)).not.toContain('model-a')
    }
  })

  it('places review and controls after signal progress and renders cards below xl', () => {
    const html = renderPage()
    const heads = [...tableOf(html).matchAll(/<th[^>]*>([^<]+)<\/th>/g)].map(
      (m) => m[1]
    )
    expect(heads.slice(0, 6)).toEqual([
      '槽位',
      'App Server 当前进程',
      '历史探测 / 调度限制',
      '复核进度',
      '复核安排',
      '操作',
    ])

    const cards = cardsOf(html)
    expect(html).toContain('class="divide-y xl:hidden" data-slot="slot-cards"')
    const okCard = rowOf(cards, 'vm-ok', 'data-slot-card=')
    expect(okCard).toContain('data-slot-schedule="on-demand"')
    expect(okCard).toContain('手动测试')
    const degCard = rowOf(cards, 'vm-deg', 'data-slot-card=')
    expect(degCard).toContain('等待有效样本')
  })

  it('shows 生图可用 only when image_key_available === true (items 5/11)', () => {
    const table = tableOf(renderPage())
    expect(rowOf(table, 'vm-res-deg', 'data-slot-row=')).toContain(
      'data-slot-image-key="true"'
    )
    expect(rowOf(table, 'vm-res-zero', 'data-slot-row=')).not.toContain(
      '生图可用'
    )
  })

  it('gives narrow-screen controls 44px targets and opaque focus rings (items 9/10)', () => {
    const html = renderPage()
    const cards = cardsOf(html)
    expect(cards).toMatch(/data-slot-action="probe"/)
    for (const m of cards.matchAll(
      /<button[^>]*data-slot-action="[^"]+"[^>]*>/g
    )) {
      expect(m[0]).toContain('h-11')
    }
    expect(html).toContain('data-review-budget="4"')
    expect(html).toContain('Dubias 长回答')
    expect(html).toContain('手动测试用音频和规则题')
    expect(html).not.toContain('手动全量测试')
    expect(html).not.toContain('定时检测间隔')
    const filters = [
      ...html.matchAll(/<button[^>]*data-slot-filter="[^"]+"[^>]*>/g),
    ].map((m) => m[0])
    expect(filters.length).toBe(5)
    for (const f of filters) {
      expect(f).toContain('h-11')
      expect(f).toContain('focus-visible:ring-ring')
      expect(f).not.toContain('ring-select-border/40')
    }
  })

  it('stops manual tests when budget runs out but preserves operator recovery', () => {
    for (const review_budget of [
      null,
      { ...detail.review_budget!, used: 6, remaining: 0 },
    ]) {
      const html = renderPage({ ...detail, review_budget })
      const buttons = Array.from(
        html.matchAll(/<button[^>]*data-slot-action="probe"[^>]*>/g)
      )
      expect(buttons).toHaveLength(10)
      for (const [markup] of buttons)
        expect(markup).toMatch(/\sdisabled(?:=|\s|>)/)
      const recover = html.match(
        /<button[^>]*data-slot-action="recover"[^>]*>/
      )?.[0]
      expect(recover).toBeTruthy()
      expect(recover).not.toMatch(/\sdisabled(?:=|\s|>)/)
    }
  })
  it('offers a retry button when the plugin detail fails to load (review suggestion B)', () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, retryOnMount: false } },
    })
    qc.setQueryData(['panel', 'plugins'], { plugins: [detail] })
    qc.getQueryCache()
      .build(qc, { queryKey: ['panel', 'plugins', 'openai-degraded', 50] })
      .setState({
        status: 'error',
        error: new Error('upstream 500'),
        fetchStatus: 'idle',
      })
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <TooltipProvider>
          <PluginsPage />
        </TooltipProvider>
      </QueryClientProvider>
    )
    expect(html).toContain('upstream 500')
    expect(html).toMatch(
      /<button[^>]*>(?:<span[^>]*>)?重试(?:<\/span>)?<\/button>/
    )
  })

  it('shows suspected_recovered badge on manual holds without releasing restriction', () => {
    const html = renderPage({
      ...detail,
      slots: [
        slot({
          vm_id: 'vm-sus',
          status: 'degraded',
          restricted: true,
          restricted_reason: 'manual_pelican_degraded',
          manual_hold: true,
          suspected_recovered: true,
          last_probe_at: at,
          last_signals: {
            quality: {
              model: 'gpt-6.3-astra',
              last_review_ms: Date.parse(at),
              last: {
                at,
                verdict: 'pass',
                requests: 3,
                method: 'dubias-v1',
                fingerprint: {
                  bank: '567fb2bf',
                  candidates: 89,
                  valid: 3,
                  code: 'match',
                  prediction: 'gpt-6.3-astra',
                  display_name: 'gpt-6.3-astra',
                  confidence: 0.992,
                  target_rank: 1,
                  target_probability: 0.992,
                },
              },
            },
          },
        }),
      ],
    })
    expect(html).toContain('data-slot-suspected-recovered="true"')
    expect(html).toContain('疑似恢复')
    expect(html).toContain('最高概率: gpt-6.3-astra 99.2%')
  })
})

describe('DubiasFingerprintPanel', () => {
  it('prominently renders top-1 model and probability across match, mismatch, and low confidence', () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, retryOnMount: false } },
    })
    const dubiasDetail: PluginDetail = {
      ...detail,
      id: 'dubias-fingerprint',
      name: 'Dubias 模型指纹',
      enabled: false,
      config: {
        interval_sec: 21600,
        model: 'gpt-6.3-astra',
        min_confidence: 0.95,
        concurrency: 1,
        sync_manual_suspect: true,
      } as unknown as PluginDetail['config'],
      slots: [
        slot({
          vm_id: 'gpt-slot-02',
          last_probe_at: at,
          last_signals: {
            code: 'match',
            valid: 3,
            top_model: 'gpt-6.3-astra',
            top_display_name: 'gpt-6.3-astra',
            top_probability: 0.986,
            target_model: 'gpt-6.3-astra',
            target_rank: 1,
            target_probability: 0.986,
          },
          restricted: true,
          restricted_reason: 'manual_pelican_degraded',
          manual_hold: true,
          suspected_recovered: true,
        }),
        slot({
          vm_id: 'gpt-slot-03',
          last_probe_at: at,
          last_signals: {
            code: 'mismatch',
            valid: 3,
            top_model: 'gpt-6.2-sol',
            top_display_name: 'gpt-6.2-sol',
            top_probability: 0.972,
            target_model: 'gpt-6.3-astra',
            target_rank: 5,
            target_probability: 0.008,
          },
        }),
        slot({
          vm_id: 'gpt-slot-04',
          last_probe_at: at,
          last_signals: {
            code: 'low_confidence',
            valid: 3,
            top_model: 'gpt-6.2-sol',
            top_display_name: 'gpt-6.2-sol',
            top_probability: 0.614,
            target_model: 'gpt-6.3-astra',
            target_rank: 2,
            target_probability: 0.312,
          },
        }),
      ],
    }
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <TooltipProvider>
          <DubiasFingerprintPanel plugin={dubiasDetail} />
        </TooltipProvider>
      </QueryClientProvider>
    )
    expect(html).toContain('最高概率模型')
    expect(html).toContain('98.6%')
    expect(html).toContain('97.2%')
    expect(html).toContain('61.4%')
    expect(html).toContain('gpt-6.2-sol')
    expect(html).toContain('指纹匹配')
    expect(html).toContain('指纹偏离')
    expect(html).toContain('疑似恢复')
    expect(html).toContain('data-slot-suspected-recovered="true"')
  })

  it('shows clear Chinese failure reason and preserves prior ranking on transient error', () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false, retryOnMount: false } },
    })
    const dubiasDetail: PluginDetail = {
      ...detail,
      id: 'dubias-fingerprint',
      name: 'Dubias 模型指纹',
      enabled: false,
      config: {
        interval_sec: 21600,
        model: 'gpt-6.3-astra',
        min_confidence: 0.95,
        concurrency: 2,
        sync_manual_suspect: true,
      } as unknown as PluginDetail['config'],
      slots: [
        slot({
          vm_id: 'gpt-slot-03',
          last_probe_detail: '5h/7d 额度已用尽（100%），暂不可采样',
          last_error: '5h/7d 额度已用尽（100%），暂不可采样',
          last_signals: { code: 'quota_exhausted', valid: 0 },
        }),
        slot({
          vm_id: 'gpt-slot-08',
          last_probe_at: at,
          last_error: '单次采样超时（流空闲超过 75 秒或总耗时超 360 秒）',
          last_signals: {
            code: 'match',
            valid: 3,
            top_model: 'gpt-6.3-astra',
            top_display_name: 'GPT-6.3 Astra',
            top_probability: 0.996,
            target_model: 'gpt-6.3-astra',
            target_rank: 1,
            target_probability: 0.996,
          },
        }),
      ],
    }
    const html = renderToStaticMarkup(
      <QueryClientProvider client={qc}>
        <TooltipProvider>
          <DubiasFingerprintPanel plugin={dubiasDetail} />
        </TooltipProvider>
      </QueryClientProvider>
    )
    expect(html).toContain('5h/7d 额度已用尽（100%），暂不可采样')
    expect(html).toContain('99.6%')
    expect(html).toContain('最近跳过/失败:')
    expect(html).toContain('单次采样超时（流空闲超过 75 秒或总耗时超 360 秒）')
    expect(html).not.toContain('未完成排名（quota_exhausted）')
  })
})
