import { qualityInfo, qualityOutcome } from './quality-review'

/** Historical evidence is evaluated separately from the current App Server route. */
export type DegradationKey = 'restricted' | 'degraded' | 'normal' | 'unknown'

export const DEGRADATION_LABEL: Record<DegradationKey, string> = {
  restricted: '受限',
  degraded: '复核异常',
  normal: '近期通过',
  unknown: '模型未探测',
}

/** title / tooltip 里附带的英文状态值。 */
export const DEGRADATION_EN: Record<DegradationKey, string> = {
  restricted: 'restricted',
  degraded: 'degraded',
  normal: 'normal',
  unknown: 'unknown',
}

type History = {
  status?: string | null
  restricted?: boolean | null
  last_probe_at?: string | null
  last_probe_result?: string | null
  detection_source?: string | null
  last_probe_detail?: string | null
  last_model?: string | null
  last_signals?: Record<string, unknown> | null
}

// This only classifies the evidence displayed in the history column. The
// scheduler's restricted flag is authoritative, even for stale probe results.
export function historyVerdict(
  state: History | null,
  now = Date.now()
): {
  key: DegradationKey
  label: string
} {
  const pending = (label: string) => ({ key: 'unknown' as const, label })
  if (!state) return pending('模型未探测')
  if (state.restricted) return { key: 'restricted', label: '受限' }
  const source = state.detection_source
  const outcome = state.last_probe_result
  if (outcome === 'error') return pending('上次探测失败')
  if (source === 'quality_review') {
    const when = Date.parse(state.last_probe_at || '')
    if (!Number.isFinite(when)) return pending('历史记录待确认')
    if (when > now + 5000) return pending('检查探测时间')
    if (now - when > 86_400_000) return pending('历史记录已过期')
    const result = qualityOutcome(state.last_signals, when, state.last_model)
    if (outcome === 'inconclusive' && result === 'mixed')
      return pending('两项结果不一致')
    if (outcome === 'inconclusive' && result === 'inconclusive')
      return pending('复核无结论')
    if (!result || result !== outcome || state.status !== outcome)
      return pending('记录不一致')
    const fingerprint = qualityInfo(state.last_signals).fingerprint
    if (fingerprint && (result === 'normal' || result === 'degraded'))
      return { key: result, label: fingerprint.title }
    if (result === 'normal') return { key: 'normal', label: '两项通过' }
    if (result === 'degraded') return { key: 'degraded', label: '两项异常' }
    return pending('待复核')
  }
  if (outcome === 'inconclusive') return pending('上次探测无结论')
  if (source === 'manual_recover') return pending('手动恢复')
  if (!state.status || state.status === 'unknown') return pending('模型未探测')
  const at = Date.parse(state.last_probe_at || '')
  if (!Number.isFinite(at)) return pending('历史记录待确认')
  if (at > now + 5000) return pending('检查探测时间')
  if (now - at > (source === 'passive' ? 30 * 60_000 : 86_400_000))
    return pending('历史记录已过期')
  if (source === 'passive') return pending('历史采样记录')
  if (!outcome || !source) return pending('历史记录待确认')
  if (outcome !== state.status) return pending('记录不一致')
  if (source === 'manual_pelican' && outcome === 'normal')
    return { key: 'normal', label: '人工通过' }
  if (source !== 'audio_probe') return pending('历史记录待确认')
  const audio = state.last_signals?.audio_check
  if (!audio || typeof audio !== 'object' || Array.isArray(audio))
    return pending('旧探针待复核')
  const row = audio as Record<string, unknown>
  if (
    row.result !== outcome ||
    !state.last_model ||
    row.model !== state.last_model ||
    typeof row.at !== 'string' ||
    Date.parse(row.at) !== at
  )
    return pending('记录不一致')
  if (outcome === 'normal') return { key: 'normal', label: '音频已接受' }
  if (outcome === 'degraded') return { key: 'degraded', label: '音频拒绝' }
  return pending('待复核')
}

export function degradationKey(state: History | null, now = Date.now()) {
  return historyVerdict(state, now).key
}

/** 受限且换代理后计数清零时的说明。 */
export const RESTRICTED_CLEARED_TEXT = '计数已清零，调度限制待人工复核'

/** 主状态胶囊配色：受限琥珀、降级红、正常绿、未探测灰。 */
export const DEGRADATION_TONE: Record<DegradationKey, string> = {
  restricted:
    'border-amber-500/40 bg-amber-500/15 text-amber-800 dark:text-amber-300',
  degraded:
    'border-[color:color-mix(in_oklch,var(--status-bad)_35%,transparent)] bg-[color:var(--status-bad-bg)] text-[color:var(--status-bad)]',
  normal:
    'border-[color:color-mix(in_oklch,var(--status-ok)_35%,transparent)] bg-[color:var(--status-ok-bg)] text-[color:var(--status-ok)]',
  unknown: 'border-border/70 bg-muted/60 text-muted-foreground',
}

export type ActiveRecoveryWarmup = {
  maxConcurrency: number
  until: string
  untilMs: number
  remainingLabel: string
}

export function activeRecoveryWarmup(
  state:
    | {
        status?: string | null
        restricted?: boolean | null
        warmup_max_concurrency?: number | null
        warmup_until?: string | null
        warmup_until_ms?: number | null
      }
    | null
    | undefined,
  now: number = Date.now()
): ActiveRecoveryWarmup | null {
  if (!state || state.restricted || state.status === 'degraded') return null
  const maxConcurrency = state.warmup_max_concurrency
  if (
    maxConcurrency == null ||
    !Number.isFinite(maxConcurrency) ||
    maxConcurrency <= 0
  ) {
    return null
  }
  const untilMs =
    state.warmup_until_ms != null && Number.isFinite(state.warmup_until_ms)
      ? state.warmup_until_ms
      : state.warmup_until
        ? Date.parse(state.warmup_until)
        : Number.NaN
  if (!Number.isFinite(untilMs) || untilMs <= now) return null
  const remainingMs = untilMs - now
  const remainingLabel =
    remainingMs >= 3_600_000
      ? `${Math.ceil(remainingMs / 3_600_000)}h`
      : `${Math.max(1, Math.ceil(remainingMs / 60_000))}m`
  return {
    maxConcurrency,
    until: state.warmup_until ?? new Date(untilMs).toISOString(),
    untilMs,
    remainingLabel,
  }
}
