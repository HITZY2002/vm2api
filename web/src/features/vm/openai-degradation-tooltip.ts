import type { OpenAiDegradationState } from '@/types/panel-vm'
import { fmtAgo, fmtIn } from '@/lib/format'
import {
  DEGRADATION_EN,
  DEGRADATION_LABEL,
  degradationKey,
  historyVerdict,
  RESTRICTED_CLEARED_TEXT,
} from './openai-degradation-state'
import { qualityInfo, reviewLabel, streakLabel } from './quality-review'

function sourceLabel(source?: string | null): string | null {
  switch (source) {
    case 'passive':
      return '被动流量检测'
    case 'quality_review':
      return '按需复核'
    case 'audio_probe':
      return '音频探针'
    case 'manual_pelican':
      return '鹈鹕人工复核'
    case 'manual_recover':
      return '手动恢复'
    default:
      return source || null
  }
}

export function legacyProbeNote(
  source?: string | null,
  detail?: string | null
) {
  if (source !== 'audio_probe') return null
  if (detail?.startsWith('200/SSE_FAIL'))
    return '旧记录只标明流失败，无法确认是否拒绝音频。'
  if (detail?.startsWith('400/AUDIO_REJECT'))
    return '旧记录将多种 400 归为音频拒绝，原因待核实。'
  return null
}

type Evidence = Pick<
  OpenAiDegradationState,
  | 'restricted'
  | 'restricted_reason'
  | 'last_signals'
  | 'last_probe_detail'
  | 'detection_source'
>

export function restrictionLabel(deg: Evidence) {
  if (!deg.restricted) return null
  if (deg.restricted_reason === 'openai_quality_rest') return '自动静置'
  if (deg.restricted_reason === 'manual_pelican_degraded') return '人工受限'
  if (deg.last_signals?.restriction_origin === 'audio_probe') return '音频受限'
  if (
    deg.last_signals?.restriction_origin === 'legacy' ||
    deg.detection_source === 'passive' ||
    legacyProbeNote(deg.detection_source, deg.last_probe_detail)
  )
    return '历史受限'
  return '受限'
}

function evidenceObject(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null
}

export function evidenceNotes(deg: Evidence, now = Date.now()) {
  const notes: string[] = []
  const manual = evidenceObject(deg.last_signals?.manual_review)
  const audio = evidenceObject(deg.last_signals?.audio_check)
  const time = (at: unknown) =>
    typeof at === 'string' && Number.isFinite(Date.parse(at))
      ? ' · ' + fmtAgo(at)
      : ''
  if (manual) {
    const verdict =
      manual.status === 'degraded'
        ? '人工限制'
        : manual.status === 'normal'
          ? '人工确认正常'
          : '手动恢复'
    notes.push(verdict + time(manual.at))
  }
  if (audio) {
    const result =
      audio.result === 'normal'
        ? '已接受'
        : audio.result === 'degraded'
          ? '明确拒绝'
          : audio.result === 'error'
            ? '失败'
            : '无结论'
    const at = typeof audio.at === 'string' ? Date.parse(audio.at) : NaN
    const expiry =
      !Number.isFinite(at) || at > now + 5000
        ? ' · 时间待确认'
        : now - at > 86_400_000
          ? ' · 已过期'
          : ''
    const model = typeof audio.model === 'string' ? ' · ' + audio.model : ''
    notes.push('最近音频' + result + model + time(audio.at) + expiry)
  }
  const reason = restrictionLabel(deg)
  if (reason === '人工受限')
    notes.push('人工降智限制，仅手动恢复；后台复核通过后标注疑似恢复，不会自动解限。')
  if (reason === '历史受限')
    notes.push('保留旧版限制，建议复核。历史计数不计入新阈值。')
  if (reason === '音频受限') notes.push('上游明确拒绝音频达到阈值。')
  if (
    deg.detection_source === 'passive' &&
    deg.last_signals?.transport === 'app-server'
  )
    notes.push('旧版按采样值判定，当前仅供观察。')
  return notes
}

/** Keep the latest audio result and operator review separate from scheduler state. */

/** 「模型降级」列的一行原因：对调度的影响、怎么测出来的、上游回了什么。没有异常返回 null。 */
export function degradationReason(
  deg: OpenAiDegradationState | null | undefined
): string | null {
  const key = degradationKey(deg ?? null)
  if (!deg || key === 'normal') return null
  if (key === 'unknown') {
    return deg.last_error ? `检测未完成：${deg.last_error}` : null
  }
  if (key === 'restricted' && deg.consecutive_degraded === 0) {
    return RESTRICTED_CLEARED_TEXT
  }
  return [
    key === 'restricted' ? '常规密钥暂停调度' : '仍在接单',
    sourceLabel(deg.detection_source),
    deg.last_probe_detail,
  ]
    .filter(Boolean)
    .join(' · ')
}

/** /vm 徽章 tooltip：状态、降智信号 x/阈值、受限与生图可用、下次定时检测。 */
export function degradationTooltip(
  deg: OpenAiDegradationState | null | undefined,
  now: number = Date.now()
): string {
  if (!deg) return DEGRADATION_LABEL.unknown + ' · 尚未执行 OpenAI 降级探测'
  const lines: string[] = []
  const { key, label } = historyVerdict(deg, now)
  const reason = restrictionLabel(deg)
  const q = qualityInfo(deg.last_signals)
  const automatic = deg.automatic_rest || reason === '自动静置'
  if (deg.restricted) {
    lines.push((reason || '受限') + ' · 常规密钥不调度')
    if (automatic) {
      lines.push(
        '恢复确认 ' + q.count + '/2 · 间隔至少 30 分钟连续两轮通过才自动恢复。'
      )
    } else if (deg.suspected_recovered) {
      lines.push('仅手动恢复 · 最近检测已通过（疑似恢复），不会自动解限。')
    } else if (deg.restricted_reason === 'manual_pelican_degraded') {
      lines.push('仅手动恢复 · 后台可复核（通过后标注疑似恢复，不会自动解限）。')
    } else {
      lines.push('仅手动恢复，不参加自动复核。')
    }
    lines.push(
      deg.image_key_available === true ? '生图专属密钥仍可用' : '生图可用性未知'
    )
  } else if (label === '模型未探测')
    lines.push('模型未探测（unknown） · 尚未完成有效降级探测')
  else lines.push(label + ' · ' + DEGRADATION_EN[key])
  if (
    deg.last_probe_result === 'inconclusive' ||
    deg.last_probe_result === 'error'
  )
    lines.push('本次探测保留原有状态，不据此增减调度限制。')
  if (
    reason === '音频受限' &&
    typeof deg.last_signals?.audio_streak === 'number'
  )
    lines.push(
      '历史明确音频拒绝 ' +
        deg.last_signals.audio_streak +
        ' 次，不计入当前阈值。'
    )
  if (q.last) {
    const expiry =
      !Number.isFinite(q.at) || q.at > now + 5000
        ? ' · 时间待确认'
        : now - q.at > 86_400_000
          ? ' · 已过期'
          : ''
    lines.push(
      '最近复核 ' +
        (q.fingerprint
          ? q.fingerprint.ranked
            ? q.fingerprint.title + ' · '
            : ''
          : reviewLabel(q.last.verdict) + ' · ') +
        q.summary +
        expiry
    )
    if (q.fingerprint && typeof q.model === 'string')
      lines.push('请求型号 ' + q.model + ' · 置信度为参考库内排名概率')
    if (Number.isFinite(q.at))
      lines.push('复核时间 ' + fmtAgo(new Date(q.at).toISOString()))
  }
  if (deg.detection_source === 'audio_probe' || deg.last_signals?.audio_check)
    lines.push(
      '旧版静音探针只验证音频请求能否完成，无法确认模型身份或推理质量。'
    )
  if (deg.detection_source === 'passive')
    lines.push('旧版被动记录不参与当前判定。')
  lines.push(...evidenceNotes(deg, now))
  const progress = deg.native_observation?.review_progress
  if (!deg.restricted && progress && deg.degraded_threshold) {
    lines.push(
      progress.model +
        ' · ' +
        streakLabel(progress, deg.degraded_threshold, now, progress.model)
    )
  }
  if (automatic && deg.next_scheduled_probe_at) {
    const due = deg.next_scheduled_probe_at
    lines.push(
      Date.parse(due) <= now
        ? '静置到期，等待空闲及预算'
        : '最早 ' + fmtIn(due, now) + '复核'
    )
  } else if (deg.scheduled_eligible && !deg.restricted)
    lines.push('符合自动复核条件时再测试。')
  else if (deg.scheduled_eligible === false && (!deg.restricted || automatic))
    lines.push('当前不参与自动复核。')
  const note = legacyProbeNote(deg.detection_source, deg.last_probe_detail)
  if (note) lines.push(note)
  const src = sourceLabel(deg.detection_source)
  if (src) lines.push(`检测来源：${src}`)
  if (deg.last_model) lines.push(`模型：${deg.last_model}`)
  if (deg.last_probe_detail) lines.push(`最近结果：${deg.last_probe_detail}`)
  if (deg.last_action && deg.last_action !== '-') {
    lines.push(`最近动作：${deg.last_action}`)
  }
  if (deg.last_probe_at) {
    lines.push(`最近检测：${fmtAgo(deg.last_probe_at)}`)
  }
  if (deg.last_error) {
    lines.push(
      `最近瞬时错误：${deg.last_error}${deg.last_error_at ? ` (${fmtAgo(deg.last_error_at)})` : ''}`
    )
  }
  return lines.join('\n')
}
