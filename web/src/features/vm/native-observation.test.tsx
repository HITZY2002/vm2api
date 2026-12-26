import type { OpenAiDegradationState, Vm } from '@/types/panel-vm'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { NativeObservationCell } from '../plugins/native-observation'
import { CodexKernelHealthFields } from './codex-kernel-health-card'
import { availableForOnboarding, localCodexDocker } from './dataplane-contract'
import { buildVmRecentEvents } from './detail-events'
import { nativeSignalGroup } from './native-route'
import { nativeRoutingLabel } from './openai-degradation-badge'
import { historyVerdict } from './openai-degradation-state'
import { degradationTooltip } from './openai-degradation-tooltip'
import { CardWindows } from './vm-quota-card'

const state: OpenAiDegradationState = {
  status: 'normal',
  consecutive_degraded: 0,
  detection_source: 'passive',
  last_probe_at: '2026-12-20T19:00:00Z',
}
const event = {
  at_ms: Date.now(),
  requested: 'model-a',
  reported: 'model-a',
  rerouted: false,
}
const change = {
  ...event,
  rerouted: true,
  from_model: 'model-a',
  to_model: 'model-b',
}

describe('native route observation', () => {
  it('does not infer a recent pass from a legacy record or missing source', () => {
    const tip = degradationTooltip(
      { ...state, detection_source: null },
      Date.parse(state.last_probe_at!)
    )
    expect(tip.split('\n')[0]).toBe('历史记录待确认 · unknown')
    expect(tip).not.toContain('音频已接受')
    expect(degradationTooltip(state)).toContain('旧版被动记录不参与当前判定')
  })
  it('requires the original response model and preserves recent warning signals across a single reference sample', () => {
    const now = 1_800_000_000_000
    const latest = {
      ...event,
      at_ms: now,
      astra: true,
      observed_top_p: 1,
      response_model: event.requested,
    }
    const recent = {
      samples: 3,
      typical: 1,
      atypical: 2,
      rerouted: 0,
      valid_until_ms: now + 10_000,
    }
    const native = { state: 'ready' as const, latest, recent }
    const view = { ...state, native_observation: native }
    expect(nativeSignalGroup(view, now)).toBe('check')
    expect(nativeRoutingLabel(view, now)?.label).toBe('采样不一致')
    expect(nativeRoutingLabel(view, now)?.latestLabel).toBe('采样符合参考')
    expect(nativeSignalGroup(view, now + 11_000)).toBe('typical')
    const route = {
      ...native,
      last_reroute: { ...change, at_ms: now - 50_000 },
    }
    expect(
      nativeRoutingLabel({ ...state, native_observation: route }, now)?.label
    ).toBe('近期改派')
    route.last_reroute.requested = 'different'
    expect(
      nativeRoutingLabel({ ...state, native_observation: route }, now)?.label
    ).toBe('采样不一致')
    for (const field of ['response_model', 'requested'] as const) {
      const noModel = {
        ...state,
        native_observation: {
          state: 'ready' as const,
          latest: { ...latest, [field]: null },
        },
      }
      expect(nativeSignalGroup(noModel, now)).toBe('limited')
      expect(nativeRoutingLabel(noModel, now)?.label).toBe('模型信息不足')
    }
  })

  it('keeps stale, contradictory and failed audio evidence out of the pass group', () => {
    const now = 1_800_000_000_000
    const at = new Date(now).toISOString()
    const model = 'gpt-6.3-astra'
    const pass = {
      ...state,
      last_probe_at: at,
      detection_source: 'audio_probe',
      last_model: model,
      last_probe_result: 'normal' as const,
      last_signals: { audio_check: { at, model, result: 'normal' } },
    }
    expect(historyVerdict(pass, now)).toEqual({
      key: 'normal',
      label: '音频已接受',
    })
    expect(degradationTooltip(pass, now)).toContain('无法确认模型身份')
    for (const patch of [
      { last_model: 'other' },
      { last_signals: {} },
      { last_probe_at: null },
      { last_probe_result: 'error' },
      { last_probe_result: 'inconclusive' },
      { detection_source: 'passive' },
    ]) {
      expect(historyVerdict({ ...pass, ...patch }, now).key).toBe('unknown')
      expect(
        historyVerdict({ ...pass, ...patch, restricted: true }, now).key
      ).toBe('restricted')
    }
    expect(historyVerdict(pass, now + 86_400_001).label).toBe('历史记录已过期')
    expect(historyVerdict(pass, now - 6_000).key).toBe('unknown')
    expect(
      historyVerdict({ ...pass, detection_source: 'manual_recover' }, now).key
    ).toBe('unknown')
  })
  it('distinguishes retained plugin state from the most recent inconclusive or failed audio probe', () => {
    for (const result of ['inconclusive', 'error'] as const) {
      const tip = degradationTooltip({
        ...state,
        detection_source: 'audio_probe',
        last_probe_result: result,
      })
      expect(tip).toContain('保留原有状态')
      expect(tip).not.toContain('音频探针通过')
    }
    const legacy = degradationTooltip({
      ...state,
      detection_source: 'audio_probe',
      status: 'degraded',
      restricted: true,
      last_probe_detail: '200/SSE_FAIL (2482ms)',
    })
    expect(legacy).toContain('旧记录只标明流失败')
    expect(legacy).toContain('仅手动恢复')
    expect(legacy).not.toContain('通过后自动恢复')
  })
  it('keeps operator holds, independent audio checks and observation-only sampling separate', () => {
    const manual = {
      ...state,
      restricted: true,
      restricted_reason: 'manual_pelican_degraded',
      detection_source: 'manual_pelican',
      degraded_threshold: 3,
      last_signals: {
        manual_review: { status: 'degraded' },
        audio_check: { result: 'normal' },
        audio_streak: 0,
      },
      native_observation: {
        state: 'ready' as const,
        latest: {
          ...event,
          response_model: 'model-a',
          astra: true,
          observed_top_p: 0.98,
        },
      },
    }
    const view = nativeRoutingLabel(manual)!
    expect(view.label).toBe('人工受限 · 采样偏离')
    expect(view.tip).toContain('单条样本不改变调度')
    expect(view.tip).toContain('最近音频已接受')
    expect(view.tip).toContain('仅手动恢复')
    expect(view.tip).not.toContain('自动恢复')
    expect(view.tip).not.toContain('0/3')
    const auto = {
      ...manual,
      restricted_reason: 'openai_degraded',
      detection_source: 'audio_probe',
      last_signals: { restriction_origin: 'audio_probe', audio_streak: 3 },
    }
    expect(nativeRoutingLabel(auto)?.label).toBe('音频受限 · 采样偏离')
    expect(degradationTooltip(auto)).toContain(
      '历史明确音频拒绝 3 次，不计入当前阈值'
    )
  })
  it('filters the latest sample independently of scheduler restrictions, age and historical counters', () => {
    const now = Date.now()
    const latest = {
      ...event,
      response_model: 'model-a',
      astra: true,
      observed_top_p: 1,
      at_ms: now,
    }
    const deg = {
      ...state,
      restricted: true,
      native_observation: { state: 'ready' as const, latest },
    }
    expect(nativeSignalGroup(deg, now)).toBe('typical')
    latest.observed_top_p = 0.98
    expect(nativeSignalGroup(deg, now)).toBe('check')
    latest.astra = false
    expect(nativeSignalGroup(deg, now)).toBe('limited')
    latest.rerouted = true
    expect(nativeSignalGroup(deg, now)).toBe('check')
    expect(nativeSignalGroup(deg, now + 31 * 60_000)).toBe('missing')
    expect(nativeSignalGroup(deg, now - 6 * 60_000)).toBe('missing')
    expect(nativeRoutingLabel(deg, now - 6 * 60_000)?.label).toContain(
      '检查系统时间'
    )
    expect(nativeSignalGroup(state, now)).toBe('missing')
  })
  it('does not count an inherited route as another reroute or a missing metric', () => {
    const result = nativeRoutingLabel({
      ...state,
      native_observation: {
        state: 'ready',
        last_reroute: change,
        latest: {
          ...event,
          astra: true,
          reported: 'model-b',
          inherited_route: true,
          observed_top_p: 1,
        },
        recent: {
          samples: 3,
          rerouted: 1,
          inherited: 2,
          typical: 0,
          atypical: 0,
        },
      },
    })
    expect(result?.label).toBe('沿用改派')
    expect(result?.recent).toContain('改派 1 · 沿用 2')
    expect(result?.recent).not.toContain('其他或缺失')
    expect(result?.tip).toContain('model-a → model-b')
  })
  it('retains the legacy view when no native data is supplied', () => {
    expect(nativeRoutingLabel(state)).toBeNull()
  })
  it('never upgrades a stale result on missing evidence or a matching name', () => {
    expect(
      nativeRoutingLabel({ ...state, native_observation: { state: 'ready' } })
        ?.label
    ).toBe('等待样本')
    expect(
      nativeRoutingLabel({
        ...state,
        native_observation: { state: 'ready', latest: event },
      })?.label
    ).toBe('未见改派通知')
    expect(
      nativeRoutingLabel({
        ...state,
        native_observation: { state: 'unavailable' },
      })?.label
    ).toBe('状态暂不可用')
    expect(
      nativeRoutingLabel({
        ...state,
        native_observation: { state: 'disabled' },
      })?.label
    ).toBe('被动检测已关')
  })
  it('separates an explicit route event, a restriction and a later sample', () => {
    const live = {
      ...state,
      restricted: true,
      native_observation: { state: 'ready' as const, latest: change },
    }
    expect(nativeRoutingLabel(live)?.label).toBe('历史受限 · 已报告改派')
    const later = nativeRoutingLabel({
      ...live,
      native_observation: {
        state: 'ready',
        latest: event,
        last_reroute: change,
      },
    })
    expect(later?.label).toBe('历史受限 · 近期改派')
    expect(later?.latestLabel).toBe('未见改派通知')
    expect(later?.tip).toContain('model-a → model-b')
    expect(later?.tip).toContain('历史探测与调度限制')
  })
})

describe('native panel views', () => {
  const live = {
    ...state,
    native_observation: {
      state: 'ready' as const,
      latest: change,
      last_reroute: change,
    },
  }
  const later = {
    ...state,
    native_observation: {
      state: 'ready' as const,
      latest: { ...event, at_ms: event.at_ms + 1000 },
      last_reroute: change,
    },
  }
  function recent(deg: OpenAiDegradationState) {
    const vm = {
      platform: 'openai',
      id: 'gpt-slot-99',
      openai_degradation: deg,
    } as Vm
    return buildVmRecentEvents({ vm }).filter(({ id }) =>
      id.startsWith('codex-native-')
    )
  }

  it('hides a cached result while pending or after a refresh failure', () => {
    const cell = (status: 'error' | 'pending' | 'success') =>
      renderToStaticMarkup(
        <NativeObservationCell state={live} status={status} />
      )
    expect(cell('pending')).toContain('读取中')
    expect(cell('error')).toContain('状态暂不可用')
    expect(cell('error')).not.toContain('model-b')
    expect(cell('success')).toContain('已报告改派')
    expect(cell('success')).toContain('model-a → model-b')
  })
  it('distinguishes a prior change from the most recent request in both views', () => {
    const html = renderToStaticMarkup(
      <NativeObservationCell state={later} status='success' />
    )
    expect(html).toContain('未见改派通知')
    expect(html).toContain('上次改派')
    expect(html).not.toContain('已报告改派')
    expect(recent(live)).toHaveLength(1)
    const events = recent(later)
    expect(events.map((e) => e.tone)).toEqual(['info', 'caution'])
    expect(events[1].detail).toBe('model-a → model-b')
    expect(events[0].timeMs).toBeGreaterThan(events[1].timeMs)
  })
  it('keeps reroutes, name differences, signal strength and age separate', () => {
    const current = {
      ...event,
      response_model: 'model-a',
      astra: true,
      observed_top_p: 0.98,
    }
    const show = (latest: typeof current) =>
      nativeRoutingLabel({
        ...state,
        native_observation: {
          state: 'ready',
          latest,
          recent: {
            samples: 6,
            typical: 2,
            atypical: 1,
            rerouted: 1,
            different: 1,
          },
        },
      })!
    expect(show(current).label).toBe('近期改派')
    expect(show(current).latestLabel).toBe('采样偏离')
    expect(show(current).metric).toBe('top_p 0.98')
    expect(show(current).recent).toContain('同模型 6 次')
    expect(show(current).recent).toContain('模型名不同 1')
    expect(show(current).recent).toContain('其他或缺失 1')
    expect(show({ ...current, observed_top_p: 1 }).latestLabel).toBe(
      '采样符合参考'
    )
    expect(show({ ...current, astra: false }).tone).toBe('restricted')
    expect(show({ ...current, observed_top_p: 2 }).metric).toBe('')
    expect(show({ ...current, rerouted: true }).label).toBe('已报告改派')
    expect(
      show(Object.assign({}, current, { response_model: 'model-b' })).label
    ).toBe('返回模型不同')
    expect(show({ ...current, reported: 'model-b' }).label).toBe('进程模型不同')
    expect(
      show({ ...current, reported: 'OpenAI/MODEL-A-fast' }).latestLabel
    ).toBe('采样偏离')
    expect(show({ ...current, reported: 'model-b' }).tip).toContain(
      '不按请求模型'
    )
    expect(show({ ...current, at_ms: Date.now() - 31 * 60 * 1000 }).label).toBe(
      '样本已过期'
    )
    expect(
      show({ ...current, at_ms: Date.now() - 31 * 60 * 1000 }).metric
    ).toBe('')
  })
  it('does not generate a new sample from a historic pass, restart or missing health check', () => {
    const html = renderToStaticMarkup(
      <NativeObservationCell state={state} status='success' />
    )
    expect(html).toContain('无进程数据')
    expect(recent(state)).toEqual([])
    for (const value of ['disabled', 'unavailable', 'ready'] as const) {
      expect(
        recent({ ...state, native_observation: { state: value } })
      ).toEqual([])
    }
  })
})

describe('local Codex onboarding', () => {
  it('allows only an explicit local Docker record without previous credentials', () => {
    const vm: Vm = {
      id: 'gpt-slot-23',
      platform: 'openai',
      family: 'codex',
      runtime_type: 'docker',
      has_token: false,
    }
    expect(availableForOnboarding(vm)).toBe(true)
    expect(
      availableForOnboarding({
        ...vm,
        runtime_type: null,
        runtime: { type: 'docker', container: 'kin-gpt-slot-23' },
      })
    ).toBe(true)
    expect(localCodexDocker({ ...vm, has_token: true })).toBe(true)
    for (const bad of [
      { id: 'gpt-slot-01' },
      { id: 'gpt-slot-023' },
      { id: 'gpt-slot-23/' },
      { node_id: 'remote' },
      { has_token: true },
      { has_token: undefined },
      { has_refresh: true },
      { runtime_type: null },
      { family: 'claude' },
      { platform: 'anthropic' },
      { runtime: { container: 'kin-gpt-slot-22' } },
      { runtime: { type: 'host' } },
      { runtime: { type: 'kvm' } },
      { dataplane: 'crag' as const },
    ])
      expect(availableForOnboarding({ ...vm, ...bad })).toBe(false)
  })
})

describe('account-scoped runtime and quota messages', () => {
  it('never infers App Server readiness or login from the local adapter alone', () => {
    const render = (runtime?: Vm['native_runtime']) =>
      renderToStaticMarkup(
        <CodexKernelHealthFields
          health={{ reachable: true, version: '0.8.0-local.14' }}
          runtime={runtime}
        />
      )
    const unknown = render()
    expect(unknown).toContain('可达')
    expect(unknown).toContain('待确认')
    expect(unknown).not.toContain('进程就绪')
    expect(render({ app_server_ready: true })).not.toContain('进程就绪')
    expect(render({ binding: 'matched' })).not.toContain('与当前账号匹配')
    const cold = render({
      app_server_ready: true,
      binding: 'cold',
      app_server_version: '0.179.0',
    })
    expect(cold).toContain('进程就绪')
    expect(cold).toContain('0.179.0')
    expect(cold).toContain('已预热，待首次请求')
    expect(cold).not.toContain('与当前账号匹配')
    expect(render({ app_server_ready: true, binding: 'matched' })).toContain(
      '与当前账号匹配'
    )
  })

  const now = 1_800_000_000_000
  function render(
    five: number,
    week: number,
    reset = now + 500000,
    extra: Partial<Vm> = {}
  ) {
    const vm: Vm = {
      id: 'gpt-slot-99',
      platform: 'openai',
      family: 'codex',
      has_token: true,
      native_runtime: {},
      codex_usage: {
        windows: [
          {
            id: '5h',
            used_percent: five,
            reset_at: new Date(reset).toISOString(),
          },
          {
            id: '7d',
            used_percent: week,
            reset_at: new Date(now + 5000000).toISOString(),
          },
        ],
      },
      ...extra,
    }
    return renderToStaticMarkup(<CardWindows vm={vm} now={now} />)
  }

  it('distinguishes independent limits from holds and expired, rounded or undated readings', () => {
    expect(render(100, 60)).toContain(
      '5 小时额度已用尽，7 天窗口的余额不能抵扣'
    )
    expect(render(30, 100)).toContain(
      '7 天额度已用尽，5 小时窗口的余额不能抵扣'
    )
    expect(render(100, 100)).toContain('均已用尽')
    expect(render(100, 60, now)).toContain('待刷新')
    expect(render(100, 60, now)).not.toContain('已用尽')
    expect(render(99.9, 60)).not.toContain('已用尽')
    expect(render(100, 60, undefined, { has_token: false })).not.toContain(
      '已用尽'
    )
    expect(
      render(20, 40, undefined, { schedule_state: 'restricted' })
    ).not.toContain('已用尽')
    expect(
      render(100, 60, undefined, {
        codex_usage: { windows: [{ id: '5h', used_percent: 100 }] },
      })
    ).not.toContain('已用尽')
  })
})
