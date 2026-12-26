import type { Vm } from '@/types/panel-vm'
import { isCodexVm } from '@/lib/vm-kind'
import { signalLabel } from './native-route'

type VmRecentEvent = {
  id: string
  kind: 'health'
  tone: 'ok' | 'info' | 'caution' | 'warn'
  title: string
  detail: string
  timeMs: number
  timeText: string
}
function fmtClock(time: number) {
  return new Date(time).toLocaleString()
}
function parseTs(value: unknown): number | null {
  if (typeof value === 'number') {
    if (!Number.isFinite(value) || value <= 0) return null
    return value > 1e12 ? value : value * 1000
  }
  if (typeof value === 'string' && value.trim()) {
    const ms = Date.parse(value)
    return Number.isFinite(ms) ? ms : null
  }
  return null
}

export function buildVmRecentEvents({ vm }: { vm: Vm }) {
  const events: VmRecentEvent[] = []
  const gpt = isCodexVm(vm)
  const deg = vm.openai_degradation
  const native = deg?.native_observation
  if (gpt && native?.state === 'ready') {
    const { latest, last_reroute: reroute } = native
    const samples = latest?.rerouted ? [latest] : [latest, reroute]
    for (const sample of samples) {
      if (!sample) continue
      const { at_ms: at, rerouted, from_model, to_model, reported } = sample
      events.push({
        id: 'codex-native-' + (rerouted ? 'reroute-' : 'sample-') + at,
        kind: 'health',
        tone:
          rerouted ||
          ['restricted', 'degraded'].includes(signalLabel(sample).tone)
            ? 'caution'
            : 'info',
        title: rerouted ? 'App Server 报告模型改派' : 'App Server 请求观测',
        detail: rerouted
          ? (from_model || '未知') + ' → ' + (to_model || '未知')
          : [
              signalLabel(sample).label,
              sample.response_model || reported,
              signalLabel(sample).metric,
            ]
              .filter(Boolean)
              .join(' · '),
        timeMs: at,
        timeText: fmtClock(at),
      })
    }
  }
  const lastProbeAt = parseTs(deg?.last_probe_at)
  const lastErrorAt = parseTs(deg?.last_error_at)
  const errorIsLatest =
    lastErrorAt && (!lastProbeAt || lastErrorAt > lastProbeAt)
  const degAt = errorIsLatest ? lastErrorAt : lastProbeAt
  const result = errorIsLatest ? 'error' : deg?.last_probe_result
  if (
    gpt &&
    degAt &&
    deg &&
    (result === 'normal' ||
      result === 'degraded' ||
      result === 'inconclusive' ||
      result === 'error')
  ) {
    events.push({
      id: `codex-deg-${degAt}`,
      kind: 'health',
      tone: result === 'normal' ? 'ok' : 'warn',
      title:
        result === 'inconclusive'
          ? 'Codex 音频探针无法判定'
          : result === 'error'
            ? 'Codex 降级检查失败'
            : result === 'degraded'
              ? 'Codex 响应出现异常信号'
              : 'Codex 历史探测未发现异常',
      detail: errorIsLatest
        ? deg.last_error || ''
        : deg.last_probe_detail ||
          (result === 'error' && lastErrorAt === lastProbeAt
            ? deg.last_error || ''
            : ''),
      timeMs: degAt,
      timeText: fmtClock(degAt),
    })
  }

  return events.sort((a, b) => b.timeMs - a.timeMs)
}
