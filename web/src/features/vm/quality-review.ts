import type { ReviewBudget } from '@/types/panel-plugins'
import type { OpenAiDegradationState } from '@/types/panel-vm'

export type ReviewProgress = NonNullable<
  OpenAiDegradationState['native_observation']
>['review_progress']

const checks = {
  pass: '通过',
  wrong: '答错',
  unsupported: '不支持',
  unknown: '无结论',
  skipped: '未执行',
} as const
const verdicts = {
  pass: '两项通过',
  failed: '两项异常',
  mixed: '结果不一致',
  inconclusive: '无结论',
  stale: '已作废',
} as const
const causes = {
  manual: '单槽手动',
  consecutive: '连续异常',
  rest_due: '静置到期',
} as const
function label(values: Record<string, string>, key: unknown, fallback = '—') {
  return typeof key === 'string' &&
    Object.prototype.hasOwnProperty.call(values, key)
    ? values[key]
    : fallback
}
export const checkLabel = (key: unknown) => label(checks, key)
export const reviewLabel = (key: unknown) => label(verdicts, key, '待确认')
export const reviewCause = (key: unknown) => label(causes, key, '其他')
function object(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === 'object' && !Array.isArray(value))
    return value as Record<string, unknown>
}
const fingerprintCodes = {
  match: '指纹匹配',
  mismatch: '指纹偏离',
  low_confidence: '置信度不足',
  other_family: '跨模型家族，待确认',
  duplicate: '回答重复',
  too_short: '有效数字不足',
  no_ranking: '无法排名',
  uncalibrated: '未校准',
  incomplete: '回答不完整',
  model_changed: '型号发生变化',
  busy: '槽位暂不可用',
  timeout: '采样超时',
  output_overflow: '输出超长已中止',
  sample_failed: '采样失败',
  scorer_unavailable: '本地评分不可用',
  stale: '已作废',
} as const

export function slotQualityBudget(
  budget: ReviewBudget | null | undefined,
  vmId: string
) {
  if (!budget) return { used: 0, limit: 0, remaining: 0, nextReleaseAt: null }
  if (budget.scope === 'per_slot') {
    const limit = budget.per_slot_limit ?? 6
    const entry = budget.by_slot?.[vmId]
    if (entry) {
      return {
        used: entry.used,
        limit: entry.limit || limit,
        remaining: Math.max(0, entry.remaining),
        nextReleaseAt: entry.next_release_at ?? null,
      }
    }
    return { used: 0, limit, remaining: limit, nextReleaseAt: null }
  }
  return {
    used: budget.used,
    limit: budget.limit,
    remaining: Math.max(0, budget.remaining),
    nextReleaseAt: budget.next_release_at ?? null,
  }
}

export function fingerprintInfo(value: unknown, target?: unknown) {
  const last = object(value)
  const method = last?.method
  const isCombined = method === 'audio-rule+dubias-v1'
  if (!last || (method !== 'dubias-v1' && !isCombined)) return null
  const fp = object(last?.fingerprint)
  const code = fp?.code
  const count =
    typeof fp?.valid === 'number' &&
    Number.isInteger(fp.valid) &&
    fp.valid >= 0 &&
    fp.valid <= 3
      ? fp.valid
      : null
  const result = label(fingerprintCodes, code, '待确认')
  const model = target ?? last?.model
  const p = fp?.confidence
  const first = fp?.prediction
  const rank = fp?.target_rank
  const prob = fp?.target_probability
  const reqOk = isCombined
    ? typeof last?.requests === 'number' &&
      last.requests >= 3 &&
      last.requests <= 6
    : last?.requests === 3
  const ranked =
    fp?.bank === '567fb2bf' &&
    fp.candidates === 89 &&
    count === 3 &&
    reqOk &&
    typeof p === 'number' &&
    p >= 0 &&
    p <= 1 &&
    typeof first === 'string' &&
    /^[A-Za-z0-9._-]{1,96}$/.test(first) &&
    typeof rank === 'number' &&
    Number.isInteger(rank) &&
    rank >= 1 &&
    rank <= 89 &&
    typeof prob === 'number' &&
    prob >= 0 &&
    prob <= p &&
    typeof model === 'string' &&
    model.startsWith('gpt-') &&
    (rank === 1
      ? first === model && Math.abs(p - prob) <= 1e-6
      : first !== model && p + prob <= 1.000001)
  const match =
    ranked &&
    p >= 0.95 &&
    rank === 1 &&
    code === 'match' &&
    (last.verdict === 'pass' || (isCombined && last.verdict === 'mixed'))
  const deviation =
    ranked &&
    p >= 0.95 &&
    rank > 1 &&
    first.startsWith('gpt-') &&
    code === 'mismatch' &&
    last.verdict === 'failed'
  const uncertain =
    (last.verdict === 'inconclusive' || (isCombined && last.verdict === 'mixed')) &&
    code !== 'match' &&
    code !== 'mismatch'
  const outcome = match
    ? 'normal'
    : deviation
      ? 'degraded'
      : uncertain
        ? 'inconclusive'
        : null
  const title =
    last.pending === true
      ? '已预留'
      : last.verdict === 'stale'
        ? '已作废'
        : outcome
          ? result
          : '记录待核对'
  const topModel = ranked ? (first as string) : null
  const topDisplayName = ranked
    ? typeof fp?.display_name === 'string' && fp.display_name.trim()
      ? fp.display_name.trim()
      : (first as string)
    : null
  const topProbability = ranked ? (p as number) : null
  const topPercent = ranked
    ? (p as number) > 0.999
      ? '>99.9%'
      : ((p as number) * 100).toFixed(1) + '%'
    : null
  const targetRank = ranked ? (rank as number) : null
  const targetProbability = ranked ? (prob as number) : null
  const prefix = 'Dubias · ' + (count === null ? '未评分' : count + '/3 有效')
  const summary = ranked
    ? prefix +
      ' · 最高概率 ' +
      topDisplayName +
      ' ' +
      topPercent +
      ' · 请求型号第 ' +
      rank +
      '/89'
    : prefix + ' · ' + title
  return {
    title,
    summary,
    outcome,
    ranked,
    model,
    topModel,
    topDisplayName,
    topProbability,
    topPercent,
    targetRank,
    targetProbability,
  }
}

export function qualityInfo(signals?: Record<string, unknown> | null) {
  const q = object(signals?.quality)
  const last = object(q?.last)
  const fingerprint = fingerprintInfo(last, q?.model)
  const at = typeof last?.at === 'string' ? Date.parse(last.at) : NaN
  const count =
    typeof q?.confirmations === 'number' &&
    Number.isInteger(q.confirmations) &&
    q.confirmations >= 0 &&
    q.confirmations <= 2
      ? q.confirmations
      : 0
  return {
    last,
    at,
    count,
    model: q?.model,
    next: q?.next_review_ms,
    reason: q?.reason,
    aligned: Number.isFinite(at) && q?.last_review_ms === at,
    fingerprint,
    summary:
      last?.method === 'audio-rule+dubias-v1' && fingerprint
        ? '音频' +
          checkLabel(last.audio) +
          ' · 规则' +
          checkLabel(last.behavior) +
          ' · ' +
          fingerprint.summary
        : fingerprint?.summary ??
          (last
            ? '音频' +
              checkLabel(last.audio) +
              ' · 规则' +
              checkLabel(last.behavior)
            : ''),
  }
}

export function streakLabel(
  p: ReviewProgress,
  threshold: number,
  now: number,
  model: string
) {
  if (
    !p ||
    p.model !== model ||
    !Number.isInteger(p.consecutive) ||
    p.consecutive < 0 ||
    p.consecutive > 20
  )
    return '等待有效样本'
  if (
    p.consecutive > 0 &&
    (typeof p.valid_until_ms !== 'number' ||
      !Number.isFinite(p.valid_until_ms) ||
      p.valid_until_ms <= now)
  )
    return '样本待刷新'
  return '连续异常 ' + p.consecutive + '/' + threshold
}

/** Compare evidence, state, model and timestamps before showing a positive result. */
export function qualityOutcome(
  signals: Record<string, unknown> | null | undefined,
  at: number,
  model?: string | null
) {
  const q = qualityInfo(signals)
  if (!q.aligned || !model || model !== q.model || q.at !== at || !q.last)
    return null
  if (q.last.method === 'audio-rule+dubias-v1') {
    const { verdict } = q.last
    if (verdict === 'pass') return 'normal'
    if (verdict === 'failed') return 'degraded'
    if (verdict === 'mixed') return 'mixed'
    if (verdict === 'inconclusive') return 'inconclusive'
    return null
  }
  if (q.fingerprint) return q.fingerprint.outcome
  if (q.last.method !== undefined && q.last.method !== 'audio-rule') return null
  const { audio, behavior, verdict } = q.last
  const badAudio = audio === 'wrong' || audio === 'unsupported'
  if (verdict === 'pass' && audio === 'pass' && behavior === 'pass')
    return 'normal'
  if (verdict === 'failed' && badAudio && behavior === 'wrong')
    return 'degraded'
  if (
    verdict === 'mixed' &&
    ((badAudio && behavior === 'pass') ||
      (audio === 'pass' && behavior === 'wrong'))
  )
    return 'mixed'
  if (verdict === 'inconclusive') return 'inconclusive'
  return null
}
