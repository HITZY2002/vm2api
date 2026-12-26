import type { NativeModelEvent, OpenAiDegradationState } from '@/types/panel-vm'
import { fmtAgo } from '@/lib/format'
import {
  degradationTooltip,
  restrictionLabel,
} from './openai-degradation-tooltip'

const modelKey = (name?: string | null) =>
  name
    ?.toLowerCase()
    .replace(/^openai\//, '')
    .replace(/-fast$/, '') || ''

export function signalLabel(sample: NativeModelEvent) {
  const p = sample.observed_top_p
  const valid = typeof p === 'number' && p >= 0 && p <= 1
  const metric = valid
    ? 'top_p ' + (p === 1 ? '1.00' : Number(p.toFixed(4)))
    : ''
  const actual = sample.response_model
  const asked = sample.requested
  const different = actual && asked && modelKey(actual) !== modelKey(asked)
  if (sample.rerouted)
    return { label: '已报告改派', tone: 'restricted', metric } as const
  if (sample.inherited_route)
    return { label: '沿用改派', tone: 'restricted', metric } as const
  if (different)
    return { label: '返回模型不同', tone: 'restricted', metric } as const
  if (sample.reported && asked && modelKey(sample.reported) !== modelKey(asked))
    return { label: '进程模型不同', tone: 'restricted', metric } as const
  if (valid && (!modelKey(actual) || !modelKey(asked)))
    return { label: '模型信息不足', tone: 'unknown', metric } as const
  if (valid && sample.astra && Math.abs(p - 0.98) < 0.001)
    return { label: '采样偏离', tone: 'degraded', metric } as const
  if (valid && sample.astra && Math.abs(p - 1) < 0.001)
    return { label: '采样符合参考', tone: 'normal', metric } as const
  if (actual && asked)
    return { label: '返回模型一致', tone: 'unknown', metric } as const
  return { label: '未见改派通知', tone: 'unknown', metric } as const
}

export const NATIVE_FILTERS = [
  ['all', '全部'],
  ['check', '需关注'],
  ['typical', '采样符合参考'],
  ['limited', '信号不足'],
  ['missing', '无近期样本'],
] as const
export type NativeFilter = (typeof NATIVE_FILTERS)[number][0]

const staleSample = (at: number, now: number) =>
  !Number.isFinite(at) || now - at > 30 * 60 * 1000 || at > now + 5_000

function routeReview(
  event: NonNullable<OpenAiDegradationState['native_observation']>,
  latest: NativeModelEvent,
  now: number
) {
  const recent =
    event.recent &&
    (event.recent.valid_until_ms == null || event.recent.valid_until_ms >= now)
      ? event.recent
      : null
  const change = event.last_reroute
  const changed =
    change?.rerouted &&
    change.to_model &&
    !staleSample(change.at_ms, now) &&
    modelKey(latest.requested) &&
    modelKey(change.requested) === modelKey(latest.requested)
  const signal = signalLabel(latest)
  let review = ''
  if (signal.tone !== 'restricted') {
    if (changed || recent?.rerouted || recent?.inherited) review = '近期改派'
    else if (recent?.different) review = '近期模型名不同'
    else if (latest.astra && recent?.atypical) {
      if (recent.typical || signal.tone === 'normal') review = '采样不一致'
      else if (recent.atypical > 1) review = '多次采样偏离'
      else if (signal.tone !== 'degraded') review = '近期采样偏离'
    }
  }
  return { signal, recent, review }
}

// Route alerts are independent of the scheduler and historical probe verdicts.
export function nativeSignalGroup(
  deg?: OpenAiDegradationState | null,
  now = Date.now()
): Exclude<NativeFilter, 'all'> {
  const event = deg?.native_observation
  const latest = event?.state === 'ready' ? event.latest : null
  if (!latest || staleSample(latest.at_ms, now)) return 'missing'
  const {
    review,
    signal: { tone },
  } = routeReview(event!, latest, now)
  if (review || tone === 'restricted' || tone === 'degraded') return 'check'
  return tone === 'normal' ? 'typical' : 'limited'
}

export function nativeRoutingLabel(
  deg: OpenAiDegradationState,
  now = Date.now()
) {
  const event = deg.native_observation
  if (!event) return null
  const latest = event.state === 'ready' ? event.latest : null
  const summary = latest && routeReview(event, latest, now)
  const signal = summary?.signal
  const stale = latest && staleSample(latest.at_ms, now)
  const future = latest && latest.at_ms > now + 5_000
  const label =
    event.state === 'disabled'
      ? '被动检测已关'
      : event.state === 'unavailable'
        ? '状态暂不可用'
        : future
          ? '检查系统时间'
          : stale
            ? '样本已过期'
            : summary?.review || signal?.label || '等待样本'
  const notes = [
    '来自该槽位当前的官方 App Server 进程。',
    '连续有效异常可触发复核。单条样本不改变调度，也不会切换代理。',
  ]
  let recent = ''
  if (event.state === 'ready') {
    if (!latest) notes.push('尚未收到可用样本。')
    if (latest && signal) {
      notes.push('最近请求 ' + fmtAgo(new Date(latest.at_ms).toISOString()))
      if (summary?.review && !stale)
        notes.push(
          '最近一次为「' + signal.label + '」，同模型近期记录仍需复核。'
        )
      if (latest.requested) notes.push('请求模型 ' + latest.requested)
      if (latest.reported) notes.push('进程报告模型 ' + latest.reported)
      if (latest.response_model) notes.push('响应模型 ' + latest.response_model)
      if (latest.inherited_route)
        notes.push('同一轮工具回传沿用此前的模型，本次未收到新的改派通知。')
      if (future) notes.push('时间戳比本地时间快 5 秒以上，暂不采用此样本。')
      else if (stale)
        notes.push('上次观测为「' + signal.label + '」，已超过 30 分钟。')
      if (signal.metric) notes.push(signal.metric)
      if (signal.tone === 'restricted') {
        notes.push('该响应的路由或模型名有变化，不按请求模型的采样参考值判断。')
      } else if (latest.astra) {
        notes.push(
          'Astra 的 top_p 参考值为 1。0.98 表示采样差异，不能证明模型降级。'
        )
      } else {
        notes.push('该模型不使用 top_p 判断降级。')
      }
      if (!signal.metric) notes.push('本次未取得 top_p。')
      if (summary?.recent && !stale) {
        const { samples, typical, atypical, rerouted, inherited, different } =
          summary.recent
        recent = '近 30 分钟 · 同模型 ' + samples + ' 次 · 改派 ' + rerouted
        if (inherited) recent += ' · 沿用 ' + inherited
        if (different) recent += ' · 模型名不同 ' + different
        if (latest.astra)
          recent += ' · 参考值 ' + typical + ' · 偏离 ' + atypical
        if (latest.astra) {
          const other =
            samples -
            typical -
            atypical -
            rerouted -
            (different ?? 0) -
            (inherited ?? 0)
          if (other > 0) recent += ' · 其他或缺失 ' + other
        }
        notes.push(recent + '（最多 20 条近期响应）')
      }
    }
    const change = event.last_reroute ?? (latest?.rerouted ? latest : null)
    if (change?.rerouted && change.to_model)
      notes.push(
        '最近改派 ' +
          (change.from_model || '未知') +
          ' → ' +
          change.to_model +
          '，' +
          fmtAgo(new Date(change.at_ms).toISOString())
      )
    notes.push(
      '不同名称可能来自模型别名或版本差异。路由与采样值均无法证明实际推理质量。'
    )
  }
  if (event.state === 'unavailable') notes.push('未取得该槽的有效健康响应。')
  if (event.state === 'disabled') notes.push('插件的被动检测开关已关闭。')
  if (deg.last_probe_at || deg.restricted || deg.last_signals?.audio_check)
    notes.push('', '历史探测与调度限制', degradationTooltip(deg, now))
  return {
    label: deg.restricted ? restrictionLabel(deg) + ' · ' + label : label,
    tone: deg.restricted
      ? ('restricted' as const)
      : stale
        ? ('unknown' as const)
        : summary?.review || signal?.tone === 'degraded'
          ? ('restricted' as const)
          : (signal?.tone ?? ('unknown' as const)),
    latestLabel: !stale && summary?.review ? signal?.label : undefined,
    metric: stale ? '' : (signal?.metric ?? ''),
    recent,
    tip: notes.join('\n'),
  }
}
